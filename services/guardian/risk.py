"""Position Guardian risk model. Pure integer math, no network, no keys.

Answers one question for a collateralised debt position: how far can the
collateral price fall before the protocol allows liquidation?

    distance_bps = (price - liquidation_price) / price, in basis points

Two entry points produce the same Assessment:
  * assess_collateral_ratio: protocols with a minimum collateral ratio
    (Liquity: liquidatable when coll * price / debt < MCR);
  * assess_health_factor: protocols that publish a health factor
    (Aave: liquidatable when HF < 1).

Rules that keep alerts honest:
  * Unknown or stale inputs give level UNKNOWN. They never give SAFE.
  * Levels use hysteresis, so a position sitting on a boundary does not
    flap between two levels and spam alerts.
  * This is information, not advice, and not a guarantee that a liquidation
    will be preceded by an alert: prices can gap between observations.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import List, Optional

SCALE = 10 ** 18
BPS = 10_000
CLOCK_TOLERANCE_SECONDS = 300

LEVEL_NO_DEBT = "NO_DEBT"
LEVEL_SAFE = "SAFE"
LEVEL_WATCH = "WATCH"
LEVEL_DANGER = "DANGER"
LEVEL_CRITICAL = "CRITICAL"
LEVEL_LIQUIDATABLE = "LIQUIDATABLE"
LEVEL_UNKNOWN = "UNKNOWN"

# Severity order for escalation decisions. UNKNOWN is handled separately.
SEVERITY = {LEVEL_NO_DEBT: 0, LEVEL_SAFE: 0, LEVEL_WATCH: 1, LEVEL_DANGER: 2,
            LEVEL_CRITICAL: 3, LEVEL_LIQUIDATABLE: 4}

REASON_PRICE_UNKNOWN = "PRICE_UNKNOWN"
REASON_DATA_STALE = "DATA_STALE"
REASON_INVALID_INPUT = "INVALID_INPUT"
REASON_ZERO_COLLATERAL = "ZERO_COLLATERAL_WITH_DEBT"


@dataclass(frozen=True)
class Thresholds:
    """Distance to liquidation, in bps of the current price, at which each level starts.
    Defaults: watch at 25%, danger at 10%, critical at 3%."""
    watch_bps: int = 2500
    danger_bps: int = 1000
    critical_bps: int = 300
    # To step DOWN a level the distance must clear the boundary by this margin.
    hysteresis_bps: int = 100
    # Observations older than this are not trusted.
    max_data_age_seconds: int = 900

    def __post_init__(self):
        values = (self.critical_bps, self.danger_bps, self.watch_bps)
        if any(isinstance(v, bool) or not isinstance(v, int) for v in values + (self.hysteresis_bps, self.max_data_age_seconds)):
            raise ValueError("thresholds must be integers")
        if not 0 < self.critical_bps < self.danger_bps < self.watch_bps < BPS:
            raise ValueError("need 0 < critical < danger < watch < 10000 bps")
        if not 0 <= self.hysteresis_bps < self.critical_bps:
            raise ValueError("hysteresis must be >= 0 and smaller than the critical threshold")
        if self.max_data_age_seconds <= 0:
            raise ValueError("max_data_age_seconds must be positive")


@dataclass(frozen=True)
class Assessment:
    level: str
    distance_bps: Optional[int]          # None when unknown or no debt
    liquidation_price: Optional[int]     # same units as the input price; None when unknown
    reasons: tuple = ()

    @property
    def known(self) -> bool:
        return self.level != LEVEL_UNKNOWN


def _unknown(*reasons: str) -> Assessment:
    return Assessment(LEVEL_UNKNOWN, None, None, tuple(reasons))


def _is_uint(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _raw_level(distance_bps: int, t: Thresholds) -> str:
    # LIQUIDATABLE is decided only by the protocol's own rule in the callers.
    # Distance 0 here means "at the boundary but not past it", which is CRITICAL.
    if distance_bps <= t.critical_bps:
        return LEVEL_CRITICAL
    if distance_bps <= t.danger_bps:
        return LEVEL_DANGER
    if distance_bps <= t.watch_bps:
        return LEVEL_WATCH
    return LEVEL_SAFE


def _level_with_hysteresis(distance_bps: int, t: Thresholds, previous_level: Optional[str]) -> str:
    """Escalation is immediate. De-escalation needs the distance to clear the
    previous level's upper boundary by the hysteresis margin."""
    raw = _raw_level(distance_bps, t)
    if previous_level not in SEVERITY or SEVERITY[raw] >= SEVERITY[previous_level]:
        return raw
    # LIQUIDATABLE is a fact about the protocol rule, not a band: no hysteresis.
    upper = {LEVEL_CRITICAL: t.critical_bps, LEVEL_DANGER: t.danger_bps,
             LEVEL_WATCH: t.watch_bps}.get(previous_level)
    if upper is not None and distance_bps <= upper + t.hysteresis_bps:
        return previous_level
    return raw


def _stale(observed_at: Optional[int], now: Optional[int], t: Thresholds) -> bool:
    if observed_at is None or now is None:
        return False
    # A block cannot really be in the future; allow for a clock that is a little behind.
    return now - observed_at > t.max_data_age_seconds or observed_at > now + CLOCK_TOLERANCE_SECONDS


def assess_collateral_ratio(collateral: int, debt: int, price: Optional[int], min_ratio: int,
                            thresholds: Thresholds = Thresholds(), previous_level: Optional[str] = None,
                            observed_at: Optional[int] = None, now: Optional[int] = None) -> Assessment:
    """collateral and debt in atomic units; price and min_ratio scaled by 1e18.
    Liquidatable when collateral * price // debt < min_ratio (Liquity's ICR < MCR)."""
    if not _is_uint(collateral) or not _is_uint(debt) or not _is_uint(min_ratio) or min_ratio <= SCALE:
        return _unknown(REASON_INVALID_INPUT)
    if debt == 0:
        return Assessment(LEVEL_NO_DEBT, None, None)
    if _stale(observed_at, now, thresholds):
        return _unknown(REASON_DATA_STALE)
    if price is None:
        return _unknown(REASON_PRICE_UNKNOWN)
    if not _is_uint(price) or price == 0:
        return _unknown(REASON_INVALID_INPUT)
    if collateral == 0:
        return Assessment(LEVEL_LIQUIDATABLE, 0, None, (REASON_ZERO_COLLATERAL,))
    # Highest price at which the position is still below the minimum ratio.
    liquidation_price = (debt * min_ratio - 1) // collateral
    if collateral * price // debt < min_ratio:
        return Assessment(LEVEL_LIQUIDATABLE, 0, liquidation_price)
    distance = (price - liquidation_price) * BPS // price
    return Assessment(_level_with_hysteresis(distance, thresholds, previous_level), distance, liquidation_price)


def assess_health_factor(health_factor: Optional[int], thresholds: Thresholds = Thresholds(),
                         previous_level: Optional[str] = None, has_debt: bool = True,
                         observed_at: Optional[int] = None, now: Optional[int] = None) -> Assessment:
    """health_factor scaled by 1e18; liquidatable below 1e18 (Aave).
    distance = 1 - 1/HF: the uniform fall in collateral value that brings HF to 1.
    It is exact for one volatile collateral against stable debt and an
    approximation for mixed positions. No liquidation price is returned."""
    if not has_debt:
        return Assessment(LEVEL_NO_DEBT, None, None)
    if _stale(observed_at, now, thresholds):
        return _unknown(REASON_DATA_STALE)
    if health_factor is None:
        return _unknown(REASON_PRICE_UNKNOWN)
    if not _is_uint(health_factor):
        return _unknown(REASON_INVALID_INPUT)
    if health_factor < SCALE:
        return Assessment(LEVEL_LIQUIDATABLE, 0, None)
    distance = (health_factor - SCALE) * BPS // health_factor
    return Assessment(_level_with_hysteresis(distance, thresholds, previous_level), distance, None)


# ------------------------------------------------------------------ alert policy

ALERT_ESCALATED = "ESCALATED"
ALERT_WORSENED = "WORSENED"
ALERT_REMINDER = "REMINDER"
ALERT_RECOVERED = "RECOVERED"
ALERT_DATA_UNAVAILABLE = "DATA_UNAVAILABLE"
ALERT_DATA_RESTORED = "DATA_RESTORED"


@dataclass(frozen=True)
class AlertPolicy:
    # Levels below this are visible on request but are not pushed.
    minimum_level: str = LEVEL_DANGER
    # Nothing changed: at most one reminder per interval.
    reminder_seconds: int = 24 * 3600
    # Short gaps in the data are normal; report only longer ones.
    blind_seconds: int = 3600

    def __post_init__(self):
        if self.minimum_level not in (LEVEL_WATCH, LEVEL_DANGER, LEVEL_CRITICAL):
            raise ValueError("minimum_level must be WATCH, DANGER or CRITICAL")
        if self.reminder_seconds <= 0 or self.blind_seconds < 0:
            raise ValueError("intervals must be positive")


@dataclass(frozen=True)
class AlertState:
    """What the user was last told. Persist this per watched position."""
    level: Optional[str] = None           # worst level told since the last recovery; None: nothing told
    distance_bps: Optional[int] = None    # smallest distance told since the last recovery
    last_alert_at: Optional[int] = None
    blind_since: Optional[int] = None     # first unknown reading of the current gap
    blind_told: bool = False


@dataclass(frozen=True)
class Decision:
    alert: Optional[str]
    state: AlertState


def decide_alert(state: AlertState, assessment: Assessment, now: int,
                 policy: AlertPolicy = AlertPolicy()) -> Decision:
    """Decides whether to notify, and returns the state to store.

    A message must tell the user something new:
    * ESCALATED: a worse level than anything told since the last recovery.
    * WORSENED: same level, but the distance is half of what they were told.
    * REMINDER: still at or above the minimum level a full interval later.
    * RECOVERED: once, on return to SAFE or NO_DEBT, only if they were alerted.
    * DATA_UNAVAILABLE: once, after a gap longer than blind_seconds. Never
      treated as safe. DATA_RESTORED follows only if the gap was reported.
    Improving and then returning to a level already told is not news.
    """
    if not assessment.known:
        since = now if state.blind_since is None else state.blind_since
        tell = not state.blind_told and now - since >= policy.blind_seconds
        return Decision(ALERT_DATA_UNAVAILABLE if tell else None,
                        replace(state, blind_since=since, blind_told=state.blind_told or tell))

    was_told_blind = state.blind_told
    state = replace(state, blind_since=None, blind_told=False)
    restored = ALERT_DATA_RESTORED if was_told_blind else None
    level, distance = assessment.level, assessment.distance_bps

    if SEVERITY[level] == 0:
        if state.level is not None:
            return Decision(ALERT_RECOVERED, AlertState())
        return Decision(restored, state)
    if SEVERITY[level] < SEVERITY[policy.minimum_level]:
        return Decision(restored, state)

    alert = None
    if state.level is None or SEVERITY[level] > SEVERITY[state.level]:
        alert = ALERT_ESCALATED
    elif distance is not None and state.distance_bps and distance * 2 <= state.distance_bps:
        alert = ALERT_WORSENED
    elif state.last_alert_at is None or now - state.last_alert_at >= policy.reminder_seconds:
        alert = ALERT_REMINDER
    if alert is None:
        return Decision(restored, state)
    told = [d for d in (state.distance_bps, distance) if d is not None]
    worst_level = level if state.level is None or SEVERITY[level] > SEVERITY[state.level] else state.level
    return Decision(alert, AlertState(worst_level, min(told) if told else None, now))


def price_drop_percent(assessment: Assessment) -> Optional[str]:
    """Human-readable distance, e.g. '12.34'. None when unknown."""
    if assessment.distance_bps is None:
        return None
    return f"{assessment.distance_bps // 100}.{assessment.distance_bps % 100:02d}"


def worst(levels: List[str]) -> Optional[str]:
    known = [lvl for lvl in levels if lvl in SEVERITY]
    return max(known, key=lambda lvl: SEVERITY[lvl]) if known else None

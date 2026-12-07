from __future__ import annotations

import math
from dataclasses import dataclass

from engine.domain.models import ServiceLevel


@dataclass(frozen=True, slots=True)
class SlaTerms:
    """Contractual breach terms per product, expressed against the freight charge.

    Penalty for ``L`` minutes late on a waybill billed ``C`` is
    ``min(cap_ratio * C, penalty_ratio * C * (exp(L / tau) - 1))``. The exponential
    mirrors tiered express contracts: the first hour costs a goodwill credit, a
    missed delivery wave costs a refund plus consequential charges. Beyond
    ``max_lateness_minutes`` the consignment is treated as failed and rebooked on a
    commercial carrier at ``rebook_usd_per_kg`` on top of the capped penalty.
    """

    penalty_ratio: float
    tau_minutes: float
    cap_ratio: float
    max_lateness_minutes: int
    rebook_usd_per_kg: float

    def penalty(self, lateness_minutes: float, freight_charge_usd: float) -> float:
        if lateness_minutes <= 0 or freight_charge_usd <= 0:
            return 0.0
        exponent = min(lateness_minutes / self.tau_minutes, 50.0)
        raw = self.penalty_ratio * freight_charge_usd * math.expm1(exponent)
        return min(self.cap_ratio * freight_charge_usd, raw)

    @property
    def saturation_minutes(self) -> float:
        """Lateness at which the exponential reaches the cap (independent of charge)."""
        return self.tau_minutes * math.log1p(self.cap_ratio / self.penalty_ratio)

    def tier_breakpoints(self, tiers: int, freight_charge_usd: float) -> list[tuple[int, float]]:
        """Convex piecewise-linear approximation of the penalty curve.

        Returns ``(offset_minutes, incremental_slope_usd_per_minute)`` pairs. Summing
        ``slope_k * max(0, L - offset_k)`` over all tiers reproduces the secant
        through ``tiers + 1`` equally spaced points up to saturation, which is what
        the routing solver can express with soft upper bounds on cumul variables.
        """
        step = self.saturation_minutes / tiers
        points = [k * step for k in range(tiers + 1)]
        slopes = [
            (
                self.penalty(points[k + 1], freight_charge_usd)
                - self.penalty(points[k], freight_charge_usd)
            )
            / step
            for k in range(tiers)
        ]
        result: list[tuple[int, float]] = []
        previous = 0.0
        for offset, slope in zip(points[:-1], slopes, strict=True):
            result.append((round(offset), slope - previous))
            previous = slope
        return result

    def unserved_cost(self, freight_charge_usd: float, chargeable_kg: int) -> float:
        return self.cap_ratio * freight_charge_usd + self.rebook_usd_per_kg * chargeable_kg


SLA_TERMS: dict[ServiceLevel, SlaTerms] = {
    ServiceLevel.PRIORITY_EXPRESS: SlaTerms(
        penalty_ratio=0.35,
        tau_minutes=180.0,
        cap_ratio=3.0,
        max_lateness_minutes=18 * 60,
        rebook_usd_per_kg=9.5,
    ),
    ServiceLevel.TIME_DEFINITE: SlaTerms(
        penalty_ratio=0.20,
        tau_minutes=360.0,
        cap_ratio=1.5,
        max_lateness_minutes=30 * 60,
        rebook_usd_per_kg=6.0,
    ),
    ServiceLevel.DEFERRED: SlaTerms(
        penalty_ratio=0.08,
        tau_minutes=1440.0,
        cap_ratio=0.6,
        max_lateness_minutes=60 * 60,
        rebook_usd_per_kg=3.2,
    ),
}

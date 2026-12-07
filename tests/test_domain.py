from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from pydantic import ValidationError

from engine.domain.models import (
    DisruptionKind,
    HubDisruption,
    Incoterm,
    LocalWindow,
    ServiceLevel,
    TransportMode,
    awb_with_check_digit,
)
from engine.domain.network import (
    NetworkConditions,
    PlanningClock,
    local_window_intervals,
    merge_intervals,
    next_open_minute,
)
from engine.domain.penalties import SLA_TERMS
from engine.domain.reference import HUBS
from tests.conftest import EPOCH, ShipmentFactory


class TestAirWaybill:
    def test_check_digit_is_serial_mod_seven(self) -> None:
        assert awb_with_check_digit("615", 1234567) == "615-12345675"

    def test_rejects_bad_check_digit(self, make_shipment: ShipmentFactory) -> None:
        valid = make_shipment("DXB")
        payload = valid.model_dump() | {"awb": "615-12345670"}
        with pytest.raises(ValidationError, match="modulus-7"):
            type(valid).model_validate(payload)

    def test_rejects_malformed_number(self, make_shipment: ShipmentFactory) -> None:
        valid = make_shipment("DXB")
        with pytest.raises(ValidationError, match="NNN-NNNNNNNC"):
            type(valid).model_validate(valid.model_dump() | {"awb": "61512345675"})


class TestShipment:
    def test_chargeable_weight_uses_iata_volumetric_divisor(
        self, make_shipment: ShipmentFactory
    ) -> None:
        light = make_shipment("DXB", weight_kg=100.0)
        bulky = type(light).model_validate(light.model_dump() | {"volume_cm3": 1_200_000})
        assert bulky.chargeable_weight_kg == 200

    def test_rejects_same_origin_and_destination(self, make_shipment: ShipmentFactory) -> None:
        valid = make_shipment("DXB")
        with pytest.raises(ValidationError, match="origin and destination"):
            type(valid).model_validate(valid.model_dump() | {"destination": "LEJ"})

    @pytest.mark.parametrize(
        ("term", "expected"),
        [(Incoterm.DDP, True), (Incoterm.DAP, True), (Incoterm.FCA, False), (Incoterm.EXW, False)],
    )
    def test_carrier_clearance_follows_d_terms(self, term: Incoterm, expected: bool) -> None:
        assert term.carrier_clears_import is expected


class TestDisruption:
    def test_window_must_be_ordered(self) -> None:
        with pytest.raises(ValidationError, match="end after it starts"):
            HubDisruption(
                disruption_id="X",
                hub="FRA",
                kind=DisruptionKind.FOG,
                starts_at=EPOCH,
                ends_at=EPOCH,
            )

    def test_fog_only_restricts_air(self) -> None:
        fog = HubDisruption(
            disruption_id="X",
            hub="LEJ",
            kind=DisruptionKind.FOG,
            starts_at=EPOCH,
            ends_at=EPOCH + timedelta(hours=2),
            closes_hub=True,
        )
        assert fog.affected_modes == frozenset({TransportMode.AIR})


class TestTimeline:
    def test_merge_intervals(self) -> None:
        assert merge_intervals([(5, 10), (0, 3), (9, 12), (12, 14), (20, 20)]) == [(0, 3), (5, 14)]

    def test_next_open_skips_chained_blocks(self) -> None:
        assert next_open_minute([(0, 10), (10, 20), (30, 40)], 5) == 20
        assert next_open_minute([(0, 10), (30, 40)], 25) == 25

    def test_wrapping_local_window(self) -> None:
        window = LocalWindow(start=time(23, 0), end=time(5, 0))
        assert window.contains(time(23, 30))
        assert window.contains(time(4, 59))
        assert not window.contains(time(5, 0))

    def test_fra_curfew_in_utc_minutes(self) -> None:
        clock = PlanningClock(datetime(2026, 12, 8, 12, 0, tzinfo=UTC), 24 * 60)
        curfew = HUBS["FRA"].curfew
        assert curfew is not None
        intervals = local_window_intervals(curfew, "Europe/Berlin", clock)
        # 23:00-05:00 CET is 22:00-04:00 UTC, i.e. minutes 600-960 after a 12:00Z epoch.
        assert intervals == [(600, 960)]

    def test_curfew_tracks_summer_time(self) -> None:
        clock = PlanningClock(datetime(2026, 7, 1, 12, 0, tzinfo=UTC), 24 * 60)
        curfew = HUBS["FRA"].curfew
        assert curfew is not None
        assert local_window_intervals(curfew, "Europe/Berlin", clock) == [(540, 900)]

    def test_curfew_does_not_block_trucks(self, nominal: NetworkConditions) -> None:
        assert nominal.arrival_blocks("FRA", TransportMode.AIR)
        assert nominal.arrival_blocks("FRA", TransportMode.ROAD) == []


class TestPenalties:
    @pytest.mark.parametrize("level", list(ServiceLevel))
    def test_penalty_is_zero_on_time_and_capped(self, level: ServiceLevel) -> None:
        terms = SLA_TERMS[level]
        assert terms.penalty(0, 1000.0) == 0.0
        assert terms.penalty(-30, 1000.0) == 0.0
        assert terms.penalty(10_000, 1000.0) == pytest.approx(terms.cap_ratio * 1000.0)

    def test_penalty_is_convex_before_cap(self) -> None:
        terms = SLA_TERMS[ServiceLevel.PRIORITY_EXPRESS]
        a, b, c = (terms.penalty(m, 1000.0) for m in (60, 120, 180))
        assert c - b > b - a > 0

    def test_express_escalates_faster_than_deferred(self) -> None:
        express = SLA_TERMS[ServiceLevel.PRIORITY_EXPRESS].penalty(240, 1000.0)
        deferred = SLA_TERMS[ServiceLevel.DEFERRED].penalty(240, 1000.0)
        assert express > 5 * deferred

    @pytest.mark.parametrize("level", list(ServiceLevel))
    def test_tiers_reproduce_secant_at_breakpoints(self, level: ServiceLevel) -> None:
        terms = SLA_TERMS[level]
        tiers = terms.tier_breakpoints(4, 2_000.0)
        assert all(slope > 0 for _, slope in tiers)

        def linearised(minutes: float) -> float:
            return sum(slope * max(0.0, minutes - offset) for offset, slope in tiers)

        step = terms.saturation_minutes / 4
        for k in range(5):
            exact = terms.penalty(k * step, 2_000.0)
            assert linearised(k * step) == pytest.approx(exact, rel=0.02, abs=5.0)
        midpoint = 1.5 * step
        assert linearised(midpoint) >= terms.penalty(midpoint, 2_000.0)


class TestConditions:
    def test_unknown_hub_rejected(self, clock: PlanningClock) -> None:
        bogus = HubDisruption(
            disruption_id="X",
            hub="ZZZ",
            kind=DisruptionKind.FOG,
            starts_at=EPOCH,
            ends_at=EPOCH + timedelta(hours=1),
        )
        with pytest.raises(ValueError, match="unknown hub"):
            NetworkConditions(HUBS, clock, (bogus,))

    def test_dwell_only_while_active(self, nominal: NetworkConditions) -> None:
        congestion = HubDisruption(
            disruption_id="X",
            hub="DXB",
            kind=DisruptionKind.HUB_CONGESTION,
            starts_at=EPOCH + timedelta(hours=2),
            ends_at=EPOCH + timedelta(hours=4),
            added_dwell_minutes=90,
        )
        conditions = nominal.with_disruptions([congestion])
        assert conditions.dwell_at("DXB", 60, TransportMode.AIR) == 0
        assert conditions.dwell_at("DXB", 150, TransportMode.AIR) == 90
        assert conditions.static_dwell("DXB", TransportMode.AIR) == 90

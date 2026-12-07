from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from engine.domain.models import DisruptionKind, HubDisruption


@dataclass(frozen=True, slots=True)
class Scenario:
    key: str
    title: str
    hub: str
    kind: DisruptionKind
    start_offset_hours: float
    duration_hours: float
    closes_hub: bool = False
    added_dwell_minutes: int = 0
    clearance_delay_minutes: int = 0
    visibility_m: int | None = None
    narrative: str = ""

    def materialise(self, epoch: datetime, sequence: int = 1) -> HubDisruption:
        start = epoch + timedelta(hours=self.start_offset_hours)
        return HubDisruption(
            disruption_id=f"OPS-{self.hub}-{start:%m%d%H%M}-{sequence:02d}",
            hub=self.hub,
            kind=self.kind,
            starts_at=start,
            ends_at=start + timedelta(hours=self.duration_hours),
            closes_hub=self.closes_hub,
            added_dwell_minutes=self.added_dwell_minutes,
            clearance_delay_minutes=self.clearance_delay_minutes,
            visibility_m=self.visibility_m,
            source="scenario",
            narrative=self.narrative,
        )


SCENARIOS: dict[str, Scenario] = {
    s.key: s
    for s in (
        Scenario(
            key="lej-radiation-fog",
            title="LEJ radiation fog below CAT IIIb",
            hub="LEJ",
            kind=DisruptionKind.FOG,
            start_offset_hours=0,
            duration_hours=5,
            closes_hub=True,
            added_dwell_minutes=45,
            visibility_m=125,
            narrative="radiation fog, RVR 125 m, freighter departures suspended",
        ),
        Scenario(
            key="fra-lvp",
            title="FRA low-visibility procedures",
            hub="FRA",
            kind=DisruptionKind.FOG,
            start_offset_hours=0,
            duration_hours=10,
            added_dwell_minutes=150,
            visibility_m=300,
            narrative="LVP in force, arrival rate cut to 24 per hour",
        ),
        Scenario(
            key="dxb-airspace-closure",
            title="DXB inbound flow suspended",
            hub="DXB",
            kind=DisruptionKind.GROUND_STOP,
            start_offset_hours=0,
            duration_hours=14,
            closes_hub=True,
            narrative="regional airspace closure, inbound flow suspended",
        ),
        Scenario(
            key="dxb-hub-congestion",
            title="DXB hub congestion",
            hub="DXB",
            kind=DisruptionKind.HUB_CONGESTION,
            start_offset_hours=0,
            duration_hours=20,
            added_dwell_minutes=240,
            narrative="peak-season backlog, ULD build-up exceeds bay capacity",
        ),
        Scenario(
            key="bom-customs-hold",
            title="BOM customs hold",
            hub="BOM",
            kind=DisruptionKind.CUSTOMS_HOLD,
            start_offset_hours=0,
            duration_hours=36,
            clearance_delay_minutes=480,
            narrative="ICEGATE outage, bills of entry processed manually",
        ),
        Scenario(
            key="del-dense-fog",
            title="DEL dense fog closure",
            hub="DEL",
            kind=DisruptionKind.FOG,
            start_offset_hours=6,
            duration_hours=10,
            closes_hub=True,
            added_dwell_minutes=60,
            visibility_m=50,
            narrative="dense fog, RVR 50 m, CAT IIIb unavailable",
        ),
        Scenario(
            key="sin-thunderstorm",
            title="SIN lightning ground stop",
            hub="SIN",
            kind=DisruptionKind.GROUND_STOP,
            start_offset_hours=18,
            duration_hours=3,
            closes_hub=True,
            narrative="lightning within 5 NM, ramp operations suspended",
        ),
    )
}

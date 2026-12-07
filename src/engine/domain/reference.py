"""Reference network: hubs, lanes and a default gateway fleet.

Block times are representative scheduled freighter and road-feeder-service (RFS)
times, not live schedules. Curfews and customs windows are modelled on published
operating restrictions (FRA night-flight ban 23:00-05:00) and on brokerage cut-offs
at stations without round-the-clock clearance.
"""

from __future__ import annotations

from datetime import time

from engine.domain.models import FleetUnit, Hub, Lane, LocalWindow, TransportMode

HUBS: dict[str, Hub] = {
    hub.iata: hub
    for hub in (
        Hub(
            iata="LEJ",
            name="Leipzig/Halle",
            country="DE",
            timezone="Europe/Berlin",
            latitude=51.4239,
            longitude=12.2364,
            min_connect_minutes=75,
            sort_cutoff_local=time(23, 30),
        ),
        Hub(
            iata="FRA",
            name="Frankfurt am Main",
            country="DE",
            timezone="Europe/Berlin",
            latitude=50.0379,
            longitude=8.5622,
            min_connect_minutes=90,
            sort_cutoff_local=time(21, 0),
            curfew=LocalWindow(start=time(23, 0), end=time(5, 0)),
        ),
        Hub(
            iata="CGN",
            name="Cologne Bonn",
            country="DE",
            timezone="Europe/Berlin",
            latitude=50.8659,
            longitude=7.1427,
            min_connect_minutes=80,
            sort_cutoff_local=time(22, 0),
        ),
        Hub(
            iata="DXB",
            name="Dubai International",
            country="AE",
            timezone="Asia/Dubai",
            latitude=25.2532,
            longitude=55.3657,
            min_connect_minutes=110,
            sort_cutoff_local=time(2, 0),
            nominal_clearance_minutes=60,
        ),
        Hub(
            iata="BOM",
            name="Mumbai Chhatrapati Shivaji",
            country="IN",
            timezone="Asia/Kolkata",
            latitude=19.0896,
            longitude=72.8656,
            min_connect_minutes=120,
            sort_cutoff_local=time(5, 0),
            nominal_clearance_minutes=150,
        ),
        Hub(
            iata="DEL",
            name="Delhi Indira Gandhi",
            country="IN",
            timezone="Asia/Kolkata",
            latitude=28.5562,
            longitude=77.1000,
            min_connect_minutes=120,
            sort_cutoff_local=time(5, 0),
            nominal_clearance_minutes=150,
        ),
        Hub(
            iata="BLR",
            name="Bengaluru Kempegowda",
            country="IN",
            timezone="Asia/Kolkata",
            latitude=13.1986,
            longitude=77.7066,
            min_connect_minutes=100,
            sort_cutoff_local=time(6, 0),
            nominal_clearance_minutes=120,
            customs_closed=LocalWindow(start=time(22, 0), end=time(6, 0)),
        ),
        Hub(
            iata="SIN",
            name="Singapore Changi",
            country="SG",
            timezone="Asia/Singapore",
            latitude=1.3644,
            longitude=103.9915,
            min_connect_minutes=90,
            sort_cutoff_local=time(4, 0),
            nominal_clearance_minutes=45,
        ),
        Hub(
            iata="HKG",
            name="Hong Kong International",
            country="HK",
            timezone="Asia/Hong_Kong",
            latitude=22.3080,
            longitude=113.9185,
            min_connect_minutes=90,
            sort_cutoff_local=time(3, 30),
            nominal_clearance_minutes=45,
        ),
    )
}


def _bidirectional(
    a: str, b: str, mode: TransportMode, block_minutes: int, distance_km: int
) -> tuple[Lane, Lane]:
    return (
        Lane(
            origin=a, destination=b, mode=mode, block_minutes=block_minutes, distance_km=distance_km
        ),
        Lane(
            origin=b, destination=a, mode=mode, block_minutes=block_minutes, distance_km=distance_km
        ),
    )


_AIR = TransportMode.AIR
_ROAD = TransportMode.ROAD

LANES: tuple[Lane, ...] = tuple(
    lane
    for pair in (
        _bidirectional("LEJ", "FRA", _AIR, 55, 300),
        _bidirectional("LEJ", "CGN", _AIR, 65, 380),
        _bidirectional("LEJ", "DXB", _AIR, 350, 4_420),
        _bidirectional("LEJ", "DEL", _AIR, 465, 5_830),
        _bidirectional("LEJ", "BOM", _AIR, 520, 6_380),
        _bidirectional("LEJ", "HKG", _AIR, 655, 8_760),
        _bidirectional("FRA", "DXB", _AIR, 360, 4_840),
        _bidirectional("FRA", "BOM", _AIR, 525, 6_570),
        _bidirectional("FRA", "SIN", _AIR, 730, 10_260),
        _bidirectional("CGN", "DXB", _AIR, 370, 4_970),
        _bidirectional("DXB", "BOM", _AIR, 175, 1_930),
        _bidirectional("DXB", "DEL", _AIR, 190, 2_190),
        _bidirectional("DXB", "BLR", _AIR, 245, 2_700),
        _bidirectional("DXB", "SIN", _AIR, 430, 5_840),
        _bidirectional("DXB", "HKG", _AIR, 470, 5_950),
        _bidirectional("BOM", "BLR", _AIR, 95, 840),
        _bidirectional("DEL", "BOM", _AIR, 125, 1_150),
        _bidirectional("DEL", "BLR", _AIR, 160, 1_710),
        _bidirectional("BOM", "SIN", _AIR, 330, 3_910),
        _bidirectional("BLR", "SIN", _AIR, 260, 3_180),
        _bidirectional("SIN", "HKG", _AIR, 225, 2_580),
        _bidirectional("DEL", "HKG", _AIR, 330, 3_770),
        _bidirectional("LEJ", "FRA", _ROAD, 330, 395),
        _bidirectional("LEJ", "CGN", _ROAD, 360, 480),
        _bidirectional("FRA", "CGN", _ROAD, 150, 190),
        _bidirectional("BOM", "BLR", _ROAD, 1_080, 985),
        _bidirectional("DEL", "BOM", _ROAD, 1_560, 1_420),
    )
    for lane in pair
)

DEFAULT_FLEET: tuple[FleetUnit, ...] = (
    FleetUnit(
        unit_id="D-AALA",
        equipment="B777F",
        mode=_AIR,
        capacity_kg=102_000,
        fixed_cost_usd=14_000.0,
        cost_per_block_minute_usd=128.0,
    ),
    FleetUnit(
        unit_id="D-AALB",
        equipment="B777F",
        mode=_AIR,
        capacity_kg=102_000,
        fixed_cost_usd=14_000.0,
        cost_per_block_minute_usd=128.0,
    ),
    FleetUnit(
        unit_id="D-ALEF",
        equipment="A330-300P2F",
        mode=_AIR,
        capacity_kg=61_000,
        fixed_cost_usd=9_500.0,
        cost_per_block_minute_usd=86.0,
    ),
    FleetUnit(
        unit_id="D-ALEG",
        equipment="A330-300P2F",
        mode=_AIR,
        capacity_kg=61_000,
        fixed_cost_usd=9_500.0,
        cost_per_block_minute_usd=86.0,
    ),
    FleetUnit(
        unit_id="RFS-LEJ-0412",
        equipment="Mega trailer 13.6m",
        mode=_ROAD,
        capacity_kg=24_000,
        fixed_cost_usd=420.0,
        cost_per_block_minute_usd=1.9,
    ),
    FleetUnit(
        unit_id="RFS-LEJ-0417",
        equipment="Mega trailer 13.6m",
        mode=_ROAD,
        capacity_kg=24_000,
        fixed_cost_usd=420.0,
        cost_per_block_minute_usd=1.9,
    ),
)

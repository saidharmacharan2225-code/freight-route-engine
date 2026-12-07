"""Re-optimisation benchmark: every scenario against manifests of several sizes.

    python benchmarks/solver_bench.py --sizes 20 60 120 --time-limit 3

Prints one row per (size, scenario) and a markdown table for the README.
"""

from __future__ import annotations

import argparse
import statistics
import time
from datetime import UTC, datetime

from engine.domain.network import LaneGraph, NetworkConditions, PlanningClock
from engine.domain.reference import DEFAULT_FLEET, HUBS, LANES
from engine.ingestion.manifest import build_manifest
from engine.ingestion.scenarios import SCENARIOS
from engine.solver.cvrptw import SolverOptions
from engine.solver.service import ReroutingService

EPOCH = datetime(2026, 12, 8, 16, 0, tzinfo=UTC)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="+", default=[20, 60, 120])
    parser.add_argument("--time-limit", type=float, default=3.0)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    service = ReroutingService(
        LaneGraph(LANES), "LEJ", SolverOptions(time_limit_seconds=args.time_limit)
    )
    nominal = NetworkConditions(HUBS, PlanningClock(EPOCH, 72 * 60))
    print(
        "| AWBs | scenario | affected | cost delta USD | lateness recovered min | "
        "late before -> after | solve ms |"
    )
    print("|---:|---|---:|---:|---:|---:|---:|")
    for size in args.sizes:
        shipments = build_manifest(EPOCH, count=size, seed=args.seed)
        baseline = service.plan(shipments, DEFAULT_FLEET, nominal)
        solve_ms: list[float] = []
        for key, scenario in SCENARIOS.items():
            disruption = scenario.materialise(EPOCH)
            impact = service.assess(shipments, DEFAULT_FLEET, nominal, [disruption], baseline)
            started = time.perf_counter()
            comparison, _ = service.reroute(
                shipments, DEFAULT_FLEET, impact, nominal.with_disruptions([disruption])
            )
            wall = (time.perf_counter() - started) * 1000
            solve_ms.append(comparison.solver_execution_ms)
            print(
                f"| {size} | {key} | {len(impact.affected_awbs)} | "
                f"{comparison.cost_delta_usd:,.0f} | {comparison.time_saved_minutes} | "
                f"{len(comparison.original_route.breached_awbs)} -> "
                f"{len(comparison.rerouted_path.breached_awbs)} | "
                f"{comparison.solver_execution_ms:,.0f} (wall {wall:,.0f}) |"
            )
        print(
            f"<!-- size {size}: baseline {baseline.solver_execution_ms:,.0f} ms, "
            f"median re-solve {statistics.median(solve_ms):,.0f} ms -->"
        )


if __name__ == "__main__":
    main()

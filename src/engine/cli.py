"""End-to-end scenario runner.

``freight-sim --scenario dxb-airspace-closure`` plans a manifest out of the gateway,
injects the scenario, runs triage and prints the incident report as JSON.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from engine.ingestion.scenarios import SCENARIOS
from engine.runtime import build_runtime


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="freight-sim", description=__doc__)
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    parser.add_argument("--shipments", type=int, default=60)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--time-limit", type=float, default=3.0)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    async def run() -> dict[str, Any]:
        epoch = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        runtime = await build_runtime(
            epoch=epoch,
            shipments=args.shipments,
            seed=args.seed,
            time_limit_seconds=args.time_limit,
        )
        try:
            disruption = SCENARIOS[args.scenario].materialise(epoch)
            report = await runtime.orchestrator.handle([disruption])
            return report.model_dump(mode="json")
        finally:
            await runtime.close()

    print(json.dumps(asyncio.run(run()), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from engine.domain.models import FleetUnit, Shipment, TransportMode
from engine.domain.network import Interval, LaneGraph, NetworkConditions
from engine.domain.penalties import SLA_TERMS
from engine.solver.instance import (
    ShipmentWindow,
    TravelTable,
    UnroutableReason,
    screen_shipment,
    shipment_window,
)
from engine.solver.plan import DispatchPlan, PlannedRoute, PlannedStop

CENTS = 100
OFFLOAD_PENALTY_FLOOR_USD = 100_000.0
_STATUS_NAMES = {
    0: "NOT_SOLVED",
    1: "SUCCESS",
    2: "FEASIBLE_TIME_LIMIT",
    3: "FAIL",
    4: "FAIL_TIMEOUT",
    5: "INVALID",
    6: "INFEASIBLE",
    7: "OPTIMAL",
}


class InfeasiblePlanError(RuntimeError):
    def __init__(self, message: str, unroutable: dict[str, UnroutableReason]) -> None:
        super().__init__(message)
        self.unroutable = unroutable


@dataclass(frozen=True, slots=True)
class SolverOptions:
    time_limit_seconds: float = 4.0
    penalty_tiers: int = 4
    allow_drop: bool = True
    offload_penalty_floor_usd: float = OFFLOAD_PENALTY_FLOOR_USD
    enforce_customs_windows: bool = False
    customs_hubs: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class _Visit:
    """One way of serving a waybill: a (shipment, transport mode) node copy."""

    shipment: Shipment
    window: ShipmentWindow
    mode: TransportMode
    vehicles: tuple[int, ...]


def _remove_intervals(var: pywrapcp.IntVar, intervals: Sequence[Interval], shift: int = 0) -> None:
    for start, end in intervals:
        low, high = max(0, start - shift), end - 1 - shift
        if high >= low:
            var.RemoveInterval(low, high)


class CvrptwSolver:
    """Capacitated VRP with time windows over a gateway-out linehaul network.

    Node 0 is the gateway departure and the last node a virtual route end (open
    routes: return sectors are planned separately by network control). Every waybill
    contributes one node per transport mode able to carry it, joined in a single
    disjunction so exactly one copy is visited. Copies differ in allowed vehicles and
    in which hub restrictions apply, which is how a fog closure that grounds
    freighters but not RFS trucks is expressed without conditional constraints.

    The exponential SLA penalty is linearised into ``penalty_tiers`` convex segments.
    A routing dimension accepts one soft upper bound per cumul variable, so every tier
    beyond the first sits on a mirror dimension whose cumul is constrained equal to
    the time cumul; its soft bound carries that segment's incremental slope.
    """

    def __init__(self, graph: LaneGraph, gateway: str) -> None:
        self._graph = graph
        self._gateway = gateway

    def solve(
        self,
        shipments: Sequence[Shipment],
        fleet: Sequence[FleetUnit],
        conditions: NetworkConditions,
        options: SolverOptions | None = None,
        incumbent: DispatchPlan | None = None,
    ) -> tuple[DispatchPlan, TravelTable]:
        """Solve, optionally warm-started from ``incumbent``.

        Re-optimisation starts from the dispatch already in execution: local search
        can only improve on it under the solver's cost model, and when the incumbent
        violates the new constraints the search falls back to a cold start.
        """
        opts = options or SolverOptions()
        started = time.perf_counter()
        units = list(fleet)
        table = TravelTable(self._graph, conditions, self._gateway)

        unroutable: dict[str, UnroutableReason] = {}
        visits: list[_Visit] = []
        groups: list[list[int]] = []
        for shipment in shipments:
            reason, eligible = screen_shipment(shipment, units, table)
            if reason is not None:
                unroutable[shipment.awb] = reason
                continue
            window = shipment_window(shipment, conditions)
            group: list[int] = []
            for mode in TransportMode:
                vehicles = tuple(i for i in eligible if units[i].mode is mode)
                if vehicles:
                    group.append(len(visits) + 1)
                    visits.append(_Visit(shipment, window, mode, vehicles))
            groups.append(group)

        if not opts.allow_drop and unroutable:
            raise InfeasiblePlanError(
                f"{len(unroutable)} waybill(s) cannot be routed under current constraints",
                unroutable,
            )
        if not visits:
            return self._empty(unroutable, (), "NO_ROUTABLE_SHIPMENTS", started), table

        end_node = len(visits) + 1
        horizon = conditions.clock.horizon_minutes
        locations = [self._gateway, *(v.shipment.destination for v in visits)]
        unload = [0, *(v.window.unload for v in visits), 0]
        unreachable = horizon * 4

        manager = pywrapcp.RoutingIndexManager(
            end_node + 1, len(units), [0] * len(units), [end_node] * len(units)
        )
        routing = pywrapcp.RoutingModel(manager)

        def transit_minutes(unit: FleetUnit, from_node: int, to_node: int) -> int:
            if end_node in (from_node, to_node):
                return 0
            travel = table.minutes(unit.mode, locations[from_node], locations[to_node])
            if travel is None:
                return unreachable
            return unload[from_node] + travel

        time_callbacks: list[int] = []
        for v, unit in enumerate(units):
            time_callbacks.append(
                routing.RegisterTransitCallback(_bind_transit(manager, transit_minutes, unit))
            )
            cost_callback = routing.RegisterTransitCallback(
                _bind_cost(manager, transit_minutes, unit)
            )
            routing.SetArcCostEvaluatorOfVehicle(cost_callback, v)
            routing.SetFixedCostOfVehicle(round(unit.fixed_cost_usd * CENTS), v)

        routing.AddDimensionWithVehicleTransits(time_callbacks, horizon, horizon, False, "Time")
        time_dim = routing.GetDimensionOrDie("Time")

        demand = [0, *(v.shipment.chargeable_weight_kg for v in visits), 0]
        demand_cb = routing.RegisterUnaryTransitCallback(
            lambda index: demand[manager.IndexToNode(index)]
        )
        routing.AddDimensionWithVehicleCapacity(
            demand_cb, 0, [u.capacity_kg for u in units], True, "Payload"
        )

        for v, unit in enumerate(units):
            start_var = time_dim.CumulVar(routing.Start(v))
            start_var.SetRange(unit.available_from_minute, horizon)
            _remove_intervals(start_var, conditions.arrival_blocks(self._gateway, unit.mode))
            routing.AddVariableMinimizedByFinalizer(start_var)

        tier_dims = [time_dim]
        zero_cb = routing.RegisterTransitCallback(lambda _i, _j: 0)
        for tier in range(1, opts.penalty_tiers):
            name = f"SlaTier{tier}"
            routing.AddDimension(zero_cb, horizon, horizon, False, name)
            tier_dims.append(routing.GetDimensionOrDie(name))

        solver = routing.solver()
        for node, visit in enumerate(visits, start=1):
            index = manager.NodeToIndex(node)
            destination = visit.shipment.destination
            arrival = time_dim.CumulVar(index)
            arrival.SetRange(0, min(horizon, max(0, visit.window.hard_deadline)))
            _remove_intervals(arrival, conditions.arrival_blocks(destination, visit.mode))
            if opts.enforce_customs_windows and destination in opts.customs_hubs:
                _remove_intervals(
                    arrival, conditions.customs_blocks(destination), visit.window.unload
                )
            routing.VehicleVar(index).SetValues([-1, *visit.vehicles])
            self._apply_sla_tiers(solver, tier_dims, index, visit, opts.penalty_tiers)
            routing.AddVariableMinimizedByFinalizer(arrival)

        for group in groups:
            indices = [manager.NodeToIndex(node) for node in group]
            shipment = visits[group[0] - 1].shipment
            if opts.allow_drop:
                terms = SLA_TERMS[shipment.service_level]
                # Offloading is a dispatch-policy decision, not a margin optimisation:
                # the floor keeps the solver from dropping freight merely because a
                # sector is unprofitable, while the unserved-cost term still ranks
                # which waybills go first when capacity or windows force an offload.
                drop = opts.offload_penalty_floor_usd + 2 * terms.unserved_cost(
                    shipment.freight_charge_usd, shipment.chargeable_weight_kg
                )
                routing.AddDisjunction(indices, round(drop * CENTS), 1)
            else:
                routing.AddDisjunction(indices)

        params = pywrapcp.DefaultRoutingSearchParameters()
        params.first_solution_strategy = (
            routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
        )
        params.local_search_metaheuristic = (
            routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
        )
        params.time_limit.FromMilliseconds(max(1, round(opts.time_limit_seconds * 1000)))

        solution = None
        warm_start = self._incumbent_routes(incumbent, units, visits) if incumbent else None
        if warm_start is not None:
            routing.CloseModelWithParameters(params)
            initial = routing.ReadAssignmentFromRoutes(warm_start, True)
            if initial is not None:
                solution = routing.SolveFromAssignmentWithParameters(initial, params)
        if solution is None:
            solution = routing.SolveWithParameters(params)
        status = _STATUS_NAMES.get(routing.status(), str(routing.status()))
        if solution is None:
            if not opts.allow_drop:
                raise InfeasiblePlanError(
                    f"solver returned {status}: hard time windows or capacity cannot be met",
                    unroutable,
                )
            dropped = tuple(dict.fromkeys(v.shipment.awb for v in visits))
            return self._empty(unroutable, dropped, status, started), table

        routes: list[PlannedRoute] = []
        served: set[str] = set()
        for v, unit in enumerate(units):
            index = routing.Start(v)
            departs = solution.Value(time_dim.CumulVar(index))
            current_hub = self._gateway
            stops: list[PlannedStop] = []
            index = solution.Value(routing.NextVar(index))
            while not routing.IsEnd(index):
                visit = visits[manager.IndexToNode(index) - 1]
                shipment = visit.shipment
                served.add(shipment.awb)
                if stops and stops[-1].hub == shipment.destination:
                    last = stops[-1]
                    stops[-1] = PlannedStop(
                        hub=last.hub,
                        path=last.path,
                        awbs=(*last.awbs, shipment.awb),
                        planned_arrival_minute=last.planned_arrival_minute,
                    )
                else:
                    path = table.path(unit.mode, current_hub, shipment.destination)
                    if path is None:
                        raise RuntimeError(
                            f"solver assigned {shipment.awb} to {unit.unit_id} without a lane"
                        )
                    stops.append(
                        PlannedStop(
                            hub=shipment.destination,
                            path=path,
                            awbs=(shipment.awb,),
                            planned_arrival_minute=solution.Value(time_dim.CumulVar(index)),
                        )
                    )
                    current_hub = shipment.destination
                index = solution.Value(routing.NextVar(index))
            if stops:
                # Slack before the first stop is waiting; take it on the ground at the
                # gateway rather than airborne or on the ramp at a closed station.
                lead = table.minutes(unit.mode, self._gateway, stops[0].hub) or 0
                departs = max(departs, stops[0].planned_arrival_minute - lead)
                routes.append(
                    PlannedRoute(unit_id=unit.unit_id, departs_minute=departs, stops=tuple(stops))
                )

        dropped = tuple(
            dict.fromkeys(v.shipment.awb for v in visits if v.shipment.awb not in served)
        )
        if dropped and not opts.allow_drop:
            raise InfeasiblePlanError("solver dropped mandatory waybills", unroutable)
        plan = DispatchPlan(
            routes=tuple(routes),
            dropped=dropped,
            unroutable=unroutable,
            status=status,
            objective_value=solution.ObjectiveValue(),
            solver_execution_ms=_elapsed_ms(started),
        )
        return plan, table

    @staticmethod
    def _incumbent_routes(
        incumbent: DispatchPlan, units: list[FleetUnit], visits: list[_Visit]
    ) -> list[list[int]] | None:
        node_of = {(v.shipment.awb, v.mode): node for node, v in enumerate(visits, start=1)}
        by_unit = {route.unit_id: route for route in incumbent.routes}
        routes: list[list[int]] = []
        for unit in units:
            route = by_unit.get(unit.unit_id)
            nodes: list[int] = []
            for awb in route.awbs if route else ():
                node = node_of.get((awb, unit.mode))
                if node is not None:
                    nodes.append(node)
            routes.append(nodes)
        return routes if any(routes) else None

    @staticmethod
    def _empty(
        unroutable: dict[str, UnroutableReason],
        dropped: tuple[str, ...],
        status: str,
        started: float,
    ) -> DispatchPlan:
        return DispatchPlan(
            routes=(),
            dropped=dropped,
            unroutable=unroutable,
            status=status,
            solver_execution_ms=_elapsed_ms(started),
        )

    @staticmethod
    def _apply_sla_tiers(
        solver: pywrapcp.Solver,
        tier_dims: list[pywrapcp.RoutingDimension],
        index: int,
        visit: _Visit,
        tiers: int,
    ) -> None:
        shipment = visit.shipment
        terms = SLA_TERMS[shipment.service_level]
        breakpoints = terms.tier_breakpoints(tiers, shipment.freight_charge_usd)
        time_var = tier_dims[0].CumulVar(index)
        for tier, (offset, slope) in enumerate(breakpoints):
            dim = tier_dims[tier]
            if tier > 0:
                solver.Add(dim.CumulVar(index) == time_var)
            coefficient = max(1, round(slope * CENTS))
            dim.SetCumulVarSoftUpperBound(index, visit.window.soft_deadline + offset, coefficient)


def _bind_transit(
    manager: pywrapcp.RoutingIndexManager,
    transit: Callable[[FleetUnit, int, int], int],
    unit: FleetUnit,
) -> Callable[[int, int], int]:
    def callback(from_index: int, to_index: int) -> int:
        return transit(unit, manager.IndexToNode(from_index), manager.IndexToNode(to_index))

    return callback


def _bind_cost(
    manager: pywrapcp.RoutingIndexManager,
    transit: Callable[[FleetUnit, int, int], int],
    unit: FleetUnit,
) -> Callable[[int, int], int]:
    rate = round(unit.cost_per_block_minute_usd * CENTS)

    def callback(from_index: int, to_index: int) -> int:
        return rate * transit(unit, manager.IndexToNode(from_index), manager.IndexToNode(to_index))

    return callback


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)

# freight-route-engine

Disruption triage and re-optimisation for a gateway-out air and road freight network.
When a hub degrades (fog below CAT IIIb, an airspace closure, a customs system outage,
ramp congestion), the engine replays the dispatch plan in execution against the new
conditions, decides whether the SLA exposure justifies re-planning, re-solves a
capacitated vehicle routing problem with time windows (CVRPTW) in OR-Tools, checks the
result against hub curfews and brokerage hours, and issues a dispatch brief.

Routing arithmetic is done by OR-Tools and a deterministic simulator. A language model,
if configured, only writes the brief. Every figure it cites must already be in the facts
it was given, or the draft is thrown away.

```
                    +--------------------+      +-----------------------+
 OpenWeatherMap --->| ingestion          |      | operator console      |
 (or climatology)   |  weather (TTL)     |      |  static HTML/JS       |
                    |  telemetry_sim     |      |  SSE /api/events      |
                    +---------+----------+      +-----------+-----------+
                              | HubDisruption               | REST
                              v                             v
                    +--------------------------------------------------+
                    | agent (LangGraph)                                |
                    |  assess -> reroute -> verify -> brief            |
                    |      \-> hold ------------------^   ^            |
                    |              verify -> repair -> reroute         |
                    +------+-------------------------+-----------------+
                           |                         |
                 +---------v---------+     +---------v------------------+
                 | solver            |     | brief writers              |
                 |  CVRPTW (OR-Tools)|     |  Claude (optional)         |
                 |  plan simulator   |     |  rule engine (fallback.py) |
                 +---------+---------+     +----------------------------+
                           |
                 +---------v---------+     +----------------------------+
                 | domain            |     | persistence / infra        |
                 |  hubs, lanes,     |     |  PostgreSQL incident ledger|
                 |  waybills, SLAs   |     |  Redis weather cache       |
                 +-------------------+     +----------------------------+
```

## Layout

```
src/engine/
  domain/        models.py (AWB, Hub, Lane, FleetUnit, Shipment, HubDisruption)
                 network.py (planning clock, curfew expansion, mode-aware hub state, Dijkstra)
                 penalties.py (exponential SLA terms and their convex linearisation)
                 reference.py (LEJ gateway network: 9 hubs, 54 directed lanes, 6 units)
  solver/        cvrptw.py (OR-Tools model), simulation.py (minute-level plan replay),
                 instance.py (transit tables, screening), service.py (assess / reroute)
  agent/         graph.py (LangGraph workflow), policy.py (severity, reroute trigger),
                 verification.py, brief.py, llm.py (Claude writer), fallback.py (rule engine)
  ingestion/     weather.py (OpenWeatherMap + climatology), cache.py (memory / Redis),
                 telemetry_sim.py (hub polling), scenarios.py, manifest.py
  persistence/   incidents.py (in-memory or PostgreSQL JSONB ledger)
  api/           FastAPI app, schemas, SSE stream
  runtime.py     composition root; cli.py: freight-sim
frontend/        operator console (no build step)
benchmarks/      solver_bench.py
deploy/          nginx.conf
```

## Running

```bash
make install          # venv + editable install with dev extras
make check            # ruff, mypy --strict, pytest
make run              # API + console on http://localhost:8000
make sim SCENARIO=dxb-airspace-closure   # one incident, JSON to stdout
docker compose up --build                # api, console :8080, postgres, redis
```

All external dependencies are optional. Without `FRE_OPENWEATHER_API_KEY` telemetry comes
from deterministic climatology; without `FRE_ANTHROPIC_API_KEY` briefs come from the rule
engine; without `FRE_DATABASE_URL` / `FRE_REDIS_URL` incidents and the weather cache stay in
process. `/healthz` reports which adapter is active. See `.env.example`.

## Model

**Nodes.** Node 0 is the gateway (LEJ) departure; the last node is a virtual route end
(open routes, since return sectors are planned separately). Each waybill gets one node *per
transport mode able to carry it*, and the copies share a disjunction so exactly one is
visited. Copies differ in allowed vehicles and in which hub restrictions apply.

**Transit.** Hub-to-hub minutes come from Dijkstra over mode-specific lanes. Each
intermediate hub costs its minimum connection time plus any disruption dwell; arrival dwell
at the destination and departure delay at the gateway are added on top. A hub that closes at
any point in the horizon is excluded as a transfer point.

**Time windows.** Each waybill's arrival is bounded by `committed_by - unload - clearance`
(soft) and that plus the product's maximum tolerated lateness (hard). Curfews (FRA
23:00-05:00 local, air only) and closures are removed from cumul domains with
`RemoveInterval`, expanded from local time with DST handled by `zoneinfo`. Brokerage hours
(BLR 22:00-06:00 closed) can be enforced the same way, shifted by unload time.

**Capacity.** Chargeable weight (`max(actual, cm3 / 6000)`) against unit payload.

**Objective.** Per-vehicle activation cost plus block-minute cost, SLA penalties, and the
offload penalty on dropped waybills. The penalty for `L` minutes late on a waybill billed `C` is

```
penalty(L) = min(cap_ratio * C, penalty_ratio * C * (exp(L / tau) - 1))
```

| product | penalty_ratio | tau | cap | max lateness |
|---|---:|---:|---:|---:|
| PRIORITY_EXPRESS | 0.35 | 180 min | 3.0 x charge | 18 h |
| TIME_DEFINITE | 0.20 | 360 min | 1.5 x charge | 30 h |
| DEFERRED | 0.08 | 1440 min | 0.6 x charge | 60 h |

OR-Tools allows one soft upper bound per cumul variable, so the curve is linearised into `K`
secant segments up to saturation. Tier 0 sits on the time dimension; tiers `1..K-1` sit on
mirror dimensions whose cumuls are constrained equal to the time cumul, each carrying the
incremental slope of its segment. The sum is the convex secant approximation (verified in
`tests/test_domain.py::TestPenalties`).

**Simulator.** Reported numbers never come from the solver objective. `simulate_plan` replays
each route minute by minute: holds for curfews and closures, applies dwell only while a
disruption is active, waits for customs to open, and marks waybills beyond maximum lateness
as failed (cap plus commercial rebooking at USD/kg). `cost_delta_usd` and `time_saved_minutes`
compare simulator output for the original plan and the rerouted plan under the same
conditions.

## Workflow

1. **assess.** Replay the incumbent plan under the disruption. Score severity 0-100 from
   the disruption class (max 25), the share of express (PX + TD) revenue newly late (max 45),
   and the change in penalty exposure (max 30, saturating at USD 60k).
2. **route.** Re-solve if express revenue at risk is at or above `FRE_SLA_RISK_THRESHOLD`
   (default 15%), if any waybill would fail outright, or if severity is HIGH or worse.
   Otherwise hold.
3. **reroute.** Warm-start the solver from the incumbent plan
   (`ReadAssignmentFromRoutes`). If the simulated result is still worse than holding, return
   the incumbent with status `BASELINE_RETAINED`.
4. **verify.** Independent checks on the simulated plan: payload vs capacity, duplicate
   assignment, waybills missing, wheels-down inside a curfew or closure (advisory), and import
   clearance waiting on brokerage hours. Customs waits that cause a breach are *repairable*:
   the workflow re-solves once with those hubs' brokerage hours as hard constraints, then
   escalates if it still fails.
5. **brief.** Build a `BriefFacts` payload from solver output. The Claude writer
   (`claude-opus-5-5`, low effort, server-side refusal fallback) narrates it. Any numeric
   token missing from the payload, an API error, a timeout or a refusal sends the request to
   the rule engine instead.

`POST /api/incidents/{id}/accept` promotes a REROUTE plan to incumbent; later incidents
assess against it.

## API

| method | path | purpose |
|---|---|---|
| GET | `/healthz` | adapter status |
| GET | `/api/network` | hubs, lanes, fleet |
| GET | `/api/plan` | incumbent plan, simulated under nominal conditions |
| POST | `/api/plan/rebuild` | new manifest and plan from the current hour |
| GET | `/api/scenarios` | scenario catalogue |
| POST | `/api/scenarios/{key}/inject` | run triage for a scenario; returns `IncidentReport` |
| POST | `/api/disruptions` | run triage for an operator-defined restriction |
| GET | `/api/incidents`, `/api/incidents/{id}` | ledger |
| POST | `/api/incidents/{id}/accept` | adopt reroute |
| GET | `/api/telemetry` / POST `/api/telemetry/autopilot` | hub observations; auto-triage toggle |
| GET | `/api/events` | SSE: `telemetry.tick`, `incident.*`, `triage.*`, `plan.*`; honours `Last-Event-ID` |

OpenAPI at `/api/docs`.

## Benchmarks

`python benchmarks/solver_bench.py`. Intel Xeon 2.1 GHz, 4 vCPU, OR-Tools 9.15, Python
3.12, seed 7, six-unit fleet (2x B777F, 2x A330P2F, 2x RFS trailers), 72 h horizon,
4 penalty tiers. Cost delta is rerouted minus original (negative is a saving). Lateness is
summed over all waybills.

60 waybills, 3 s search budget:

| scenario | affected AWBs | cost delta USD | lateness recovered | late AWBs before -> after |
|---|---:|---:|---:|---:|
| lej-radiation-fog | 49 | -1,702 | 75 min | 23 -> 23 |
| fra-lvp | 0 | 0 | 0 | 12 -> 12 |
| dxb-airspace-closure | 49 | -102,022 | 9,495 min | 23 -> 9 |
| dxb-hub-congestion | 49 | -1,118 | 75 min | 21 -> 21 |
| bom-customs-hold | 7 | 0 | 0 | 12 -> 12 |
| del-dense-fog | 46 | -10,792 | 5,925 min | 23 -> 15 |
| sin-thunderstorm | 0 | 0 | 0 | 12 -> 12 |

120 waybills, 3 s vs 10 s budget:

| scenario | 3 s: cost delta / late after | 10 s: cost delta / late after |
|---|---:|---:|
| lej-radiation-fog | 0 / 21 | -39,380 / 18 |
| dxb-airspace-closure | -104,860 / 21 | -232,860 / 7 |
| del-dense-fog | 0 / 19 | -55,670 / 19 |
| dxb-hub-congestion | -369 / 17 | -29,307 / 16 |

How to read these:

- Guided local search is an anytime method. It uses its whole budget, so solve time is
  roughly `FRE_SOLVER_TIME_LIMIT_SECONDS` plus 10-40 ms of model build. At 3 s the
  120-waybill instance often stalls at the warm start.
- `fra-lvp` affects nothing because LVP restricts flights and the FRA freight already
  moves on RFS trucks.
- `bom-customs-hold` cannot be rerouted around: the freight is destined for BOM, and the
  delay is in clearance, not transport.
- With 10 s, re-solves on lightly affected scenarios also improve on the *nominal* plan
  (which had the same budget). Part of the reported saving is a re-optimisation dividend, not
  disruption recovery. The original-vs-rerouted comparison is still like for like.
- The objective trades cost against lateness. In `dxb-hub-congestion` at 10 s, lateness gets
  715 minutes worse in exchange for USD 29k lower total cost. That is the intended behaviour
  given the penalty terms, and a reason to tune them per contract.

Test suite: 82 tests, ~17 s, including solver edge cases (capacity overflow, oversize waybills,
infeasible windows under strict and drop modes, curfews, customs windows, gateway fog,
transfer exclusion) and an SSE round trip against a live uvicorn server.

## Architecture decision records

### ADR-001: OR-Tools routing over MILP

**Context.** Re-planning must finish inside a dispatch decision window (seconds) on
50-150 waybills with time windows, heterogeneous fleets and mode-specific restrictions.
**Decision.** Use the OR-Tools routing library (constraint programming with GLS) rather than
a MIP formulation.
**Consequences.** Anytime behaviour with a hard time budget, native disjunctions, per-vehicle
transit evaluators and `RemoveInterval` for curfews. No optimality gap is reported. Non-linear
costs need linearisation (ADR-003).

### ADR-002: The simulator, not the solver objective, is the source of truth

**Context.** The solver sees static matrices: worst-case dwell over the horizon, closed
hubs excluded as transfers. Real disruptions vary over time.
**Decision.** Every reported metric comes from `simulate_plan`, which replays routes minute
by minute against exact conditions. The solver only proposes sequences.
**Consequences.** The original and rerouted plans are compared like for like. The solver can
be wrong about a plan's quality, so the service falls back to the incumbent when its proposal
simulates worse (`BASELINE_RETAINED`).

### ADR-003: Exponential SLA penalty via mirror dimensions

**Context.** Express contracts escalate non-linearly. OR-Tools takes one linear soft upper
bound per cumul variable.
**Decision.** Approximate with `K` convex secant segments. Each tier beyond the first is a
zero-transit dimension whose cumul is constrained equal to the time cumul and carries one
soft bound.
**Consequences.** `K - 1` extra dimensions and `n(K - 1)` equality constraints. At `K = 4`
the build overhead is under 40 ms for 120 waybills. The approximation overestimates between
breakpoints, which biases the solver towards punctuality.

### ADR-004: Node copies per transport mode

**Context.** Fog closes a hub to freighters but not to trucks; the FRA curfew binds aircraft
only. Cumul variables are shared by every vehicle that might visit a node.
**Decision.** One node copy per feasible mode, joined by a disjunction.
**Consequences.** Restrictions stay unconditional on each copy. Model size grows to at most
`2n` nodes.

### ADR-005: Warm start from the incumbent

**Context.** Cold starts sometimes returned plans that were worse than doing nothing, and
operators distrust plans that reshuffle the whole network for a local event.
**Decision.** Seed local search with the incumbent routes (`ReadAssignmentFromRoutes`),
falling back to a cold start if they violate the new constraints.
**Consequences.** Under the solver's model, the result is never worse than the incumbent.
Plans stay close to what is already loaded.

### ADR-006: The model narrates and never computes

**Context.** Briefs must be trustworthy enough to dispatch on, and the system must work
without external APIs.
**Decision.** The LangGraph workflow sequences deterministic nodes. The only model call is
brief narration from a closed facts payload, guarded by a numeric-grounding check, with
`fallback.py` as the default writer.
**Consequences.** Triage behaves the same with or without an API key; only the prose of the
brief changes. Hallucinated figures cannot reach an operator.

### ADR-007: Offloading is a policy decision

**Context.** With realistic aircraft costs, the solver preferred dropping small
consignments to activating a rotation. That is economically rational but not how network
control operates.
**Decision.** The drop penalty is a USD 100k floor plus twice the unserved cost. The floor
makes offloading a last resort. The unserved-cost term still decides which waybills go first
when capacity forces it: deferred before express.
**Consequences.** Drops happen only under genuine capacity or window infeasibility. The floor
is configurable in `SolverOptions`.

## Limitations

- Pre-departure re-planning only; no in-flight diversion or partial-route locking.
- Single gateway, open routes; return sectors and crew duty limits are not modelled.
- Transit matrices are static per solve (ADR-002); time-dependent shortest paths would
  tighten them.
- Block times, costs, and climatology tables are representative, not live schedules or
  contracted rates.

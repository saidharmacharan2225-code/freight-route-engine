"""Rule-based dispatch brief. Used when no model is configured, when the model call
fails or refuses, and when a model draft contains figures not present in the facts."""

from __future__ import annotations

from engine.agent.brief import BriefFacts
from engine.agent.models import DispatchBrief


def _money(value: float) -> str:
    sign = "-" if value < 0 else "+"
    return f"{sign}USD {abs(value):,.0f}"


class RuleBasedBriefWriter:
    name = "rule-engine"

    async def write(self, facts: BriefFacts) -> DispatchBrief:
        return self.compose(facts)

    def compose(self, facts: BriefFacts) -> DispatchBrief:
        cause = "; ".join(facts.disruptions) or "no active disruption"
        lines = [
            f"Incident {facts.incident_id}: {cause}.",
            f"Severity {facts.severity_level} (score {facts.severity_score:.1f}); "
            f"{facts.sla_risk_ratio_pct:.1f}% of express revenue at SLA risk.",
        ]
        actions: list[str] = []

        if facts.decision == "HOLD":
            headline = f"{facts.incident_id} HOLD: exposure below reroute threshold"
            lines.append("Incumbent dispatch retained. Monitor hub status at next telemetry tick.")
            actions.append("Keep current loading plan; re-run triage if the disruption extends.")
        else:
            delta = facts.cost_delta_usd or 0.0
            saved = facts.time_saved_minutes or 0
            verb = "REROUTE" if facts.decision == "REROUTE" else "ESCALATE"
            headline = (
                f"{facts.incident_id} {verb}: {_money(delta)} total cost, "
                f"{saved} min SLA lateness recovered"
            )
            lines.append(
                f"Solver {facts.solver_status} in {facts.solver_execution_ms or 0:.0f} ms; "
                f"{facts.changed_waybill_count} waybill(s) change unit or path; "
                f"{facts.breached_after or 0} remain late after reroute."
            )
            for unit in facts.units:
                actions.append(f"Dispatch {unit}")
            for retime in facts.retimed_units:
                actions.append(f"Retime {retime}: hold on ground at gateway")
            for change in facts.changed_waybills:
                actions.append(
                    f"{change.awb} [{change.service_level}] {change.original_path} -> "
                    f"{change.rerouted_path} (late {change.original_lateness_minutes} -> "
                    f"{change.rerouted_lateness_minutes} min)"
                )
            if facts.decision == "ESCALATE":
                actions.insert(
                    0, "Duty manager sign-off required: verification found blocking issues."
                )

        for awb, reason in facts.unroutable.items():
            actions.append(f"{awb} unroutable ({reason}): offload to interline partner")
        if facts.violations:
            lines.append("Verification: " + "; ".join(facts.violations[:5]) + ".")

        return DispatchBrief(
            headline=headline, body=" ".join(lines), actions=actions, generated_by=self.name
        )

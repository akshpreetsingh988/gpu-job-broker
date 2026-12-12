"""Cost report per team (requirement 6). PLAN.md 4.7 and assumptions A20-A25.

There is one real cost: the provider's bill for each node. This module only splits
that bill; it never adds anything to it.

- Usage share: each running job pays for its own GPUs (GPUs x time x per-GPU price).
- Idle share: the rest of a node's bill (boot time, unused GPUs, empty time before
  it is stopped, and any top-up to the 10-minute minimum) goes to the team holding
  the node. Only one team can use a node at a time (A8), so that team is
  accountable for the capacity it left unused:
    * while jobs run, the team running them;
    * while the node is empty, the team that used it last;
    * before its first job (boot time), the team it was launched for.
- Platform overhead: nodes that never became ready, and nodes the broker did not
  know about after a crash (A23, A27). No team could have avoided these.

A time window (start, end] counts only the part of each node's billed time inside
it. The top-up to the 10-minute minimum is counted at the moment the node ended.
So reports for back-to-back windows add up to the report for the whole span.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from .engine import Engine
from .models import NODE_TYPES, Job, Node, NodeState

OVERHEAD = "platform-overhead"


@dataclass
class TeamCost:
    team: str
    gpu_hours: float = 0.0
    usage_cost: float = 0.0
    idle_cost: float = 0.0

    @property
    def total_cost(self) -> float:
        return self.usage_cost + self.idle_cost


@dataclass
class CostReport:
    start: int
    end: int
    teams: dict[str, TeamCost] = field(default_factory=dict)
    overhead_cost: float = 0.0
    provider_bill: float = 0.0  # worked out separately, from the provider's records

    @property
    def total_cost(self) -> float:
        return sum(t.total_cost for t in self.teams.values()) + self.overhead_cost

    def team(self, name: str) -> TeamCost:
        if name not in self.teams:
            self.teams[name] = TeamCost(name)
        return self.teams[name]

    def to_dict(self, digits: int = 4) -> dict:
        r = lambda x: round(x, digits)  # noqa: E731
        total = self.total_cost
        return {
            "window": {"start": self.start, "end": self.end},
            "teams": [
                {
                    "team": t.team,
                    "gpu_hours": r(t.gpu_hours),
                    "usage_cost": r(t.usage_cost),
                    "idle_cost": r(t.idle_cost),
                    "total_cost": r(t.total_cost),
                    "share_of_bill": r(t.total_cost / total) if total else 0.0,
                }
                for t in sorted(self.teams.values(), key=lambda t: -t.total_cost)
            ],
            "platform_overhead_cost": r(self.overhead_cost),
            "total_cost": r(total),
            "provider_bill": r(self.provider_bill),
        }


def cost_report(engine: Engine, start: int, end: int) -> CostReport:
    """Costs in the window (start, end]. `end` is capped at the current time."""
    end = min(end, engine.now)
    report = CostReport(start, end)
    min_bill = engine.config.min_billing_seconds

    jobs_by_node: dict[str, list[Job]] = defaultdict(list)
    for job in engine.jobs.values():
        if job.node_id is not None and job.started_at is not None:
            jobs_by_node[job.node_id].append(job)

    for node in engine.nodes.values():
        if node.state is NodeState.FAILED:
            report.overhead_cost += _node_bill(node.type, node.launched_at, node.ended_at, start, end, min_bill)
        else:
            _split_node(report, node, jobs_by_node[node.id], engine.now, start, end, min_bill)

    # Nodes on the provider's bill that the broker never knew (A27).
    for pnode in engine.provider.nodes.values():
        if pnode.id not in engine.nodes:
            report.overhead_cost += _node_bill(
                pnode.type, pnode.launched_at, pnode.ended_at(engine.now), start, end, min_bill)

    report.provider_bill = sum(
        _node_bill(p.type, p.launched_at, p.ended_at(engine.now), start, end, min_bill)
        for p in engine.provider.nodes.values()
    )
    return report


def _split_node(report: CostReport, node: Node, jobs: list[Job], now: int,
                start: int, end: int, min_bill: int) -> None:
    ntype = NODE_TYPES[node.type]
    per_gpu_second = ntype.price_per_gpu_second
    node_end = node.ended_at if node.ended_at is not None else now
    job_end = {j.id: (j.ended_at if j.ended_at is not None else now) for j in jobs}

    # Cut the node's life into periods where the set of running jobs does not change.
    points = sorted({node.launched_at, node_end, *(j.started_at for j in jobs), *job_end.values()})
    points = [p for p in points if node.launched_at <= p <= node_end]
    holder = node.launched_for
    for a, b in zip(points, points[1:]):
        running = [j for j in jobs if j.started_at <= a and job_end[j.id] >= b]
        if running:
            holder = running[0].team  # one team at a time (A8)
        lo, hi = max(a, start), min(b, end)
        if hi > lo:
            seconds = hi - lo
            used = 0
            for job in running:
                cost = report.team(job.team)
                cost.usage_cost += job.gpus * seconds * per_gpu_second
                cost.gpu_hours += job.gpus * seconds / 3600
                used += job.gpus
            report.team(holder).idle_cost += (ntype.gpus - used) * seconds * per_gpu_second
        # After a period, the holder stays the team that ran last, for any empty time after.

    # Top-up to the 10-minute minimum, counted when the node ended.
    if node.ended_at is not None and start < node.ended_at <= end:
        short = min_bill - (node.ended_at - node.launched_at)
        if short > 0:
            report.team(holder).idle_cost += short * ntype.price_per_hour / 3600


def _node_bill(node_type: str, launched_at: int, ended_at: int | None,
               start: int, end: int, min_bill: int) -> float:
    """The provider's bill for one node, inside the window (start, end]."""
    price = NODE_TYPES[node_type].price_per_hour
    stop = ended_at if ended_at is not None else end
    seconds = max(0, min(stop, end) - max(launched_at, start))
    bill = price * seconds / 3600
    if ended_at is not None and start < ended_at <= end:
        bill += price * max(0, min_bill - (ended_at - launched_at)) / 3600
    return bill

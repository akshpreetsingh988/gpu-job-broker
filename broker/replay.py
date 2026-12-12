"""Replay the week-long trace through the broker (requirement 8).

    uv run python -m broker.replay                   # writes results/replay_report.md
    uv run python -m broker.replay --seeds 1         # faster, one provider seed

Data cleaning (PLAN.md section 6, A28-A31):
- Times with an offset (+01:00, -07:00) are converted to UTC; rows are sorted by time.
- Rows identical in every field are submitted with the same idempotency key, so the
  broker keeps one job (A29). A variant without this shows what it changes.
- Rows the API would reject (3 or 16 GPUs) are rejected the same way and listed (A6).
- Every job runs for its actual_minutes and ends with its outcome, including failed
  and cancelled rows (the brief). The scheduler sees only estimated_minutes.

Comparisons are run on several provider seeds, because launch failures are random:
a difference smaller than the spread between seeds is not a real difference.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import math
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .clock import SimClock
from .costs import cost_report
from .engine import Engine
from .errors import InvalidJob
from .models import Config, NodeState
from .provider import FakeProvider, ProviderConfig

ROOT = Path(__file__).resolve().parent.parent
TRACE = ROOT / "docs" / "01a_trace.csv"


# ------------------------------------------------------------- loading

@dataclass
class TraceRow:
    line: int  # line number in the file, for reporting
    submitted_at: int
    team: str
    gpus: int
    estimated_minutes: int
    actual_minutes: int
    priority: str
    outcome: str
    key: str  # same for rows identical in every field


@dataclass
class TraceInfo:
    rows_in_file: int = 0
    offsets_converted: int = 0
    out_of_order: int = 0
    unreadable: list[tuple[int, str]] = field(default_factory=list)


def parse_utc(value: str) -> int:
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # no offset: the brief says times are UTC
    return int(dt.timestamp())


def load_trace(path: Path = TRACE) -> tuple[list[TraceRow], TraceInfo]:
    info = TraceInfo()
    rows: list[TraceRow] = []
    latest = None
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for line_no, raw in enumerate(csv.DictReader(fh), start=2):
            info.rows_in_file += 1
            try:
                stamp = raw["submitted_at"].strip()
                t = parse_utc(stamp)
                row = TraceRow(
                    line=line_no, submitted_at=t, team=raw["team"].strip(),
                    gpus=int(raw["gpus"]), estimated_minutes=int(raw["estimated_minutes"]),
                    actual_minutes=int(raw["actual_minutes"]), priority=raw["priority"].strip(),
                    outcome=raw["outcome"].strip(),
                    key=hashlib.sha256("|".join(raw[k] for k in raw).encode()).hexdigest()[:16],
                )
            except (KeyError, ValueError, TypeError) as e:
                info.unreadable.append((line_no, str(e)))
                continue
            if not stamp.endswith("Z"):
                info.offsets_converted += 1
            if latest is not None and t < latest:
                info.out_of_order += 1
            latest = t if latest is None else max(latest, t)
            rows.append(row)
    rows.sort(key=lambda r: (r.submitted_at, r.line))
    return rows, info


# ------------------------------------------------------------- running

@dataclass
class ReplayResult:
    label: str
    seed: int
    waits: dict[str, list[float]]  # minutes, per team
    total_cost: float
    idle_cost: float
    overhead_cost: float
    team_costs: dict[str, dict]
    duplicates: int
    rejected: list[tuple[int, str]]
    stats: dict[str, int]
    max_alive: int
    isolation_violations: int
    bill_matches: bool
    seconds: float

    @property
    def all_waits(self) -> list[float]:
        return sorted(w for ws in self.waits.values() for w in ws)


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile: the smallest value with at least p% of values at or below it."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def run_replay(rows: list[TraceRow], config: Config | None = None,
               provider_config: ProviderConfig | None = None,
               dedupe: bool = True, label: str = "") -> ReplayResult:
    started = time.perf_counter()
    config = config or Config()
    provider_config = provider_config or ProviderConfig()
    clock = SimClock(rows[0].submitted_at)
    engine = Engine(clock, FakeProvider(clock, provider_config), config)

    checks = {"max_alive": 0, "isolation_violations": 0}

    def check(e: Engine) -> None:
        alive = e.alive_nodes()
        checks["max_alive"] = max(checks["max_alive"], len(alive))
        for node in alive:
            if len({j.team for j in e.jobs_on(node)}) > 1:
                checks["isolation_violations"] += 1

    engine.on_step = check
    duplicates, rejected = 0, []
    for row in rows:
        engine.advance_to(row.submitted_at)
        key = row.key if dedupe else f"{row.key}:{row.line}"
        try:
            _, created = engine.submit(
                row.team, row.gpus, row.estimated_minutes, row.priority, client_key=key,
                sim_minutes=row.actual_minutes, sim_outcome=row.outcome)
            duplicates += not created
        except InvalidJob as e:
            rejected.append((row.line, str(e)))
    engine.run_until_idle()

    waits: dict[str, list[float]] = defaultdict(list)
    for job in engine.jobs.values():
        if job.started_at is not None:
            waits[job.team].append((job.started_at - job.submitted_at) / 60)
    report = cost_report(engine, rows[0].submitted_at - 1, engine.now)
    idle = sum(t.idle_cost for t in report.teams.values())
    return ReplayResult(
        label=label, seed=provider_config.seed, waits=dict(waits),
        total_cost=report.total_cost, idle_cost=idle, overhead_cost=report.overhead_cost,
        team_costs={t.team: {"gpu_hours": t.gpu_hours, "usage": t.usage_cost, "idle": t.idle_cost,
                             "total": t.total_cost} for t in report.teams.values()},
        duplicates=duplicates, rejected=rejected, stats=dict(engine.stats),
        max_alive=checks["max_alive"], isolation_violations=checks["isolation_violations"],
        bill_matches=math.isclose(report.total_cost, engine.provider.total_cost(), rel_tol=1e-9),
        seconds=time.perf_counter() - started,
    )


# ------------------------------------------------------------ variants

VARIANTS: list[tuple[str, Config, bool]] = [
    ("fair share (baseline)", Config(), True),
    ("FIFO", Config(policy="fifo"), True),
    ("fair, idle timeout 0 min", Config(idle_timeout_minutes=0), True),
    ("fair, idle timeout 5 min", Config(idle_timeout_minutes=5), True),
    ("fair, idle timeout 20 min", Config(idle_timeout_minutes=20), True),
    ("fair, aging every 120 min", Config(aging_minutes=120), True),
    ("fair, no deduplication", Config(), False),
]


def summarize(results: list[ReplayResult]) -> dict[str, tuple[float, float, float]]:
    """Mean, min and max over seeds for the headline numbers."""
    metrics = {
        "total_cost": [r.total_cost for r in results],
        "idle_share": [r.idle_cost / r.total_cost for r in results],
        "p50": [percentile(r.all_waits, 50) for r in results],
        "p90": [percentile(r.all_waits, 90) for r in results],
        "p99": [percentile(r.all_waits, 99) for r in results],
        "within_10": [sum(w <= 10 for w in r.all_waits) / len(r.all_waits) for r in results],
    }
    return {k: (statistics.mean(v), min(v), max(v)) for k, v in metrics.items()}


# ------------------------------------------------------------- report

def _fmt(x: float, digits: int = 1) -> str:
    return f"{x:,.{digits}f}"


def _spread(m: tuple[float, float, float], digits: int = 1, pct: bool = False) -> str:
    mean, lo, hi = (v * 100 for v in m) if pct else m
    unit = "%" if pct else ""
    if len({round(lo, digits), round(hi, digits)}) == 1:
        return f"{_fmt(mean, digits)}{unit}"
    return f"{_fmt(mean, digits)}{unit} ({_fmt(lo, digits)}–{_fmt(hi, digits)})"


def build_report(rows: list[TraceRow], info: TraceInfo, seeds: list[int]) -> str:
    out: list[str] = []
    add = out.append
    add("# Trace replay report\n")
    add("Generated by `uv run python -m broker.replay`. Times are simulated. Wait = minutes from "
        "submit to start, including node boot time. Percentiles are nearest-rank.\n")

    runs: dict[str, list[ReplayResult]] = {}
    for label, config, dedupe in VARIANTS:
        runs[label] = [run_replay(rows, config, ProviderConfig(seed=s), dedupe, label) for s in seeds]
    base = runs["fair share (baseline)"][0]

    add("## Data cleaning\n")
    add(f"- Rows in file: {info.rows_in_file}")
    add(f"- Times with a non-UTC offset, converted to UTC: {info.offsets_converted}")
    add(f"- Rows out of time order in the file, sorted: {info.out_of_order}")
    add(f"- Rows identical to an earlier row, kept once (A29): {base.duplicates}")
    for line, reason in base.rejected:
        add(f"- Rejected, line {line}: {reason}")
    for line, reason in info.unreadable:
        add(f"- Unreadable, line {line}: {reason}")
    accepted = info.rows_in_file - base.duplicates - len(base.rejected) - len(info.unreadable)
    add(f"- Jobs replayed: {accepted}\n")

    add(f"## Baseline: fair share, idle timeout 10 min, aging every 60 min (provider seed {base.seed})\n")
    add("| Team | Jobs | Wait p50 | p90 | p99 | Max | Started within 10 min | GPU-hours | Usage cost | Idle cost | Total cost |")
    add("|---|---|---|---|---|---|---|---|---|---|---|")
    teams = sorted(base.waits, key=lambda t: -len(base.waits[t]))
    for team in [*teams, "all"]:
        w = base.all_waits if team == "all" else base.waits[team]
        if team == "all":
            c = {"gpu_hours": sum(x["gpu_hours"] for x in base.team_costs.values()),
                 "usage": sum(x["usage"] for x in base.team_costs.values()),
                 "idle": base.idle_cost, "total": base.total_cost - base.overhead_cost}
        else:
            c = base.team_costs[team]
        add(f"| {team} | {len(w)} | {_fmt(percentile(w, 50))} | {_fmt(percentile(w, 90))} | "
            f"{_fmt(percentile(w, 99))} | {_fmt(max(w))} | {sum(x <= 10 for x in w) / len(w):.0%} | "
            f"{_fmt(c['gpu_hours'])} | {_fmt(c['usage'], 2)} | {_fmt(c['idle'], 2)} | {_fmt(c['total'], 2)} |")
    add(f"\nPlatform overhead (never-ready nodes): {_fmt(base.overhead_cost, 2)}. "
        f"Total cost: **{_fmt(base.total_cost, 2)}**, of which idle {base.idle_cost / base.total_cost:.0%}. "
        f"Shares add up to the provider's bill: {'yes' if base.bill_matches else 'NO'}.\n")
    add(f"Provider events: {base.stats.get('launches', 0)} launches, "
        f"{base.stats.get('capacity_failures', 0)} capacity failures, "
        f"{base.stats.get('never_ready', 0)} never-ready nodes, {base.stats.get('reaped', 0)} nodes reaped idle, "
        f"{base.stats.get('freed_for_waiting_job', 0)} empty nodes stopped early to free a slot.\n")

    add(f"## Comparison over {len(seeds)} provider seeds\n")
    add("Mean, with the range over seeds in brackets. Wait in minutes.\n")
    add("| Variant | Total cost | Idle share | Wait p50 | p90 | p99 | Started within 10 min |")
    add("|---|---|---|---|---|---|---|")
    for label, results in runs.items():
        s = summarize(results)
        add(f"| {label} | {_spread(s['total_cost'], 0)} | {_spread(s['idle_share'], 0, pct=True)} | "
            f"{_spread(s['p50'])} | {_spread(s['p90'])} | {_spread(s['p99'])} | "
            f"{_spread(s['within_10'], 0, pct=True)} |")

    add("\n## Fair share vs FIFO, per team (wait p90 in minutes, mean over seeds)\n")
    add("| Team | Jobs | Fair share p90 | FIFO p90 | Fair share p50 | FIFO p50 |")
    add("|---|---|---|---|---|---|")
    for team in teams:
        f90 = statistics.mean(percentile(r.waits[team], 90) for r in runs["fair share (baseline)"])
        o90 = statistics.mean(percentile(r.waits[team], 90) for r in runs["FIFO"])
        f50 = statistics.mean(percentile(r.waits[team], 50) for r in runs["fair share (baseline)"])
        o50 = statistics.mean(percentile(r.waits[team], 50) for r in runs["FIFO"])
        add(f"| {team} | {len(base.waits[team])} | {_fmt(f90)} | {_fmt(o90)} | {_fmt(f50)} | {_fmt(o50)} |")

    all_runs = [r for rs in runs.values() for r in rs]
    add("\n## Checks over every run\n")
    add(f"- Runs: {len(all_runs)}; most nodes alive at once: {max(r.max_alive for r in all_runs)} (limit 10)")
    add(f"- Times two teams shared a node: {sum(r.isolation_violations for r in all_runs)}")
    add(f"- Runs where team shares did not add up to the provider's bill: "
        f"{sum(not r.bill_matches for r in all_runs)}")
    add(f"- Time per replayed week: {statistics.mean(r.seconds for r in all_runs):.1f} s\n")
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trace", type=Path, default=TRACE)
    parser.add_argument("--seeds", type=int, default=5, help="number of provider seeds per variant")
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "replay_report.md")
    args = parser.parse_args()

    rows, info = load_trace(args.trace)
    text = build_report(rows, info, seeds=list(range(1, args.seeds + 1)))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(text)
    print(f"\nWritten to {args.out}")


if __name__ == "__main__":
    main()

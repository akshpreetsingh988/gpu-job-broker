"""Queue ordering: which waiting job goes next.

Two policies, so the replay can compare them (PLAN.md 4.5):
- "fair": priority first, then the team with the least recent GPU-hours, then submit time.
- "fifo": priority first, then submit time.
Both use aging (A17): a waiting job moves up one priority level per
`aging_minutes` waited, so low-priority jobs cannot wait forever.

These are plain functions of the jobs and the time, so they are easy to test
and need no saved state: after a restart they give the same answers.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from .models import Config, Job, JobStatus, Priority


def effective_priority(job: Job, now: int, config: Config) -> int:
    waited_steps = max(0, now - job.submitted_at) // (config.aging_minutes * 60)
    return min(int(Priority.HIGH), int(job.priority) + int(waited_steps))


def team_usage(jobs: Iterable[Job], now: int, config: Config) -> dict[str, float]:
    """Recent GPU-hours per team, used by fair share (A18).

    - Finished jobs count their actual GPU-hours, halved every `half_life` hours after they ended.
    - Running jobs, and queued jobs already holding GPUs on a booting node, count their
      estimated GPU-hours in full. Counting the estimate from the start means a team
      that just got many jobs placed is not treated as idle.
    """
    half_life_s = config.fair_share_half_life_hours * 3600
    usage: dict[str, float] = defaultdict(float)
    for job in jobs:
        if job.status is JobStatus.RUNNING or (job.status is JobStatus.QUEUED and job.node_id):
            usage[job.team] += job.gpus * job.estimated_minutes / 60
        elif job.is_terminal and job.started_at is not None and job.ended_at is not None:
            gpu_hours = job.gpus * (job.ended_at - job.started_at) / 3600
            usage[job.team] += gpu_hours * 0.5 ** ((now - job.ended_at) / half_life_s)
    return usage


def order_key(job: Job, now: int, config: Config, usage: dict[str, float]) -> tuple:
    """Smaller key = scheduled earlier."""
    priority = -effective_priority(job, now, config)
    if config.policy == "fair":
        return (priority, usage.get(job.team, 0.0), job.submitted_at, job.id)
    if config.policy == "fifo":
        return (priority, job.submitted_at, job.id)
    raise ValueError(f"unknown policy {config.policy!r}")

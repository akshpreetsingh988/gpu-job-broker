from dataclasses import replace

import pytest

from broker.models import Config, Job, JobStatus, Priority
from broker.scheduler import effective_priority, order_key, team_usage

HOUR = 3600


def job(id, team, submitted_at=0, priority=Priority.NORMAL, gpus=1, est=60, **kw):
    return Job(id=id, team=team, gpus=gpus, estimated_minutes=est, priority=priority,
               submitted_at=submitted_at, **kw)


def ordered(jobs, now, config, usage=None):
    usage = usage if usage is not None else team_usage(jobs, now, config)
    queued = [j for j in jobs if j.status is JobStatus.QUEUED and j.node_id is None]
    return [j.id for j in sorted(queued, key=lambda j: order_key(j, now, config, usage))]


def test_aging_raises_priority_one_level_per_hour_up_to_high():
    config = Config()
    low = job("a", "x", submitted_at=0, priority=Priority.LOW)
    assert effective_priority(low, 59 * 60, config) == Priority.LOW
    assert effective_priority(low, HOUR, config) == Priority.NORMAL
    assert effective_priority(low, 5 * HOUR, config) == Priority.HIGH


def test_priority_comes_before_fair_share():
    jobs = [
        job("busy-high", "busy", submitted_at=100, priority=Priority.HIGH),
        job("idle-normal", "idle", submitted_at=0),
    ]
    assert ordered(jobs, 100, Config(), usage={"busy": 1000.0})[0] == "busy-high"


def test_fair_share_prefers_team_with_less_recent_use():
    old = job("done", "vision", gpus=8, est=60, status=JobStatus.SUCCEEDED,
              started_at=0, ended_at=2 * HOUR)
    # Both have waited under an hour, so aging does not separate them.
    jobs = [old, job("v", "vision", submitted_at=2 * HOUR), job("s", "speech", submitted_at=2 * HOUR + 600)]
    now = 2 * HOUR + 1200
    assert ordered(jobs, now, Config(policy="fair")) == ["s", "v"]
    assert ordered(jobs, now, Config(policy="fifo")) == ["v", "s"]


def test_usage_decays_with_half_life_and_counts_running_estimates():
    config = Config(fair_share_half_life_hours=24)
    done = job("d", "t", gpus=4, status=JobStatus.SUCCEEDED, started_at=0, ended_at=HOUR)
    running = job("r", "t", gpus=2, est=90, status=JobStatus.RUNNING, started_at=HOUR, node_id="n-1")
    usage = team_usage([done, running], now=HOUR + 24 * HOUR, config=config)
    assert usage["t"] == pytest.approx(4 * 0.5 + 2 * 1.5)


def test_cancelled_before_start_counts_nothing():
    cancelled = job("c", "t", status=JobStatus.CANCELLED, ended_at=10)
    assert team_usage([cancelled], 100, Config()) == {}


def test_unknown_policy_is_rejected():
    with pytest.raises(ValueError):
        order_key(job("a", "x"), 0, replace(Config(), policy="lottery"), {})

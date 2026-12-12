from dataclasses import replace

import pytest

from broker.clock import SimClock
from broker.engine import Engine
from broker.errors import IdempotencyConflict, InvalidJob, InvalidTransition, JobNotFound
from broker.models import Config, JobStatus, NodeState
from broker.provider import FakeProvider, ProviderConfig

MIN = 60
BOOT = 5 * MIN
# No random failures, and every node boots in exactly 5 minutes.
CALM = ProviderConfig(outage_prob=0.0, fail_prob_normal=0.0, never_ready_prob=0.0,
                      boot_min_seconds=BOOT, boot_max_seconds=BOOT)


def make(config=None, provider_config=CALM):
    clock = SimClock(0)
    return Engine(clock, FakeProvider(clock, provider_config), config or Config())


def node_of(engine, job):
    return engine.nodes[job.node_id]


# --- submit and idempotency (requirement 1) -------------------------------

def test_submit_launches_cheapest_fitting_node_and_job_runs_when_ready():
    engine = make()
    job, created = engine.submit("vision", 2, 30, "normal", sim_minutes=20)
    assert created and job.status is JobStatus.QUEUED
    assert node_of(engine, job).type == "gpu-m"  # 2 GPUs -> 4-GPU node
    engine.advance_to(BOOT)
    assert job.status is JobStatus.RUNNING and job.started_at == BOOT
    engine.advance_to(BOOT + 20 * MIN)
    assert job.status is JobStatus.SUCCEEDED and job.ended_at == BOOT + 20 * MIN


@pytest.mark.parametrize("gpus,node_type", [(1, "gpu-s"), (4, "gpu-m"), (8, "gpu-l")])
def test_node_type_choice(gpus, node_type):
    engine = make()
    job, _ = engine.submit("t", gpus, 30)
    assert node_of(engine, job).type == node_type


def test_same_key_same_request_returns_same_job():
    engine = make()
    first, created1 = engine.submit("nlp", 1, 30, "high", client_key="k1")
    again, created2 = engine.submit("nlp", 1, 30, "high", client_key="k1")
    assert created1 and not created2 and again is first
    assert len(engine.jobs) == 1


def test_same_key_different_request_is_a_conflict():
    engine = make()
    engine.submit("nlp", 1, 30, client_key="k1")
    with pytest.raises(IdempotencyConflict):
        engine.submit("nlp", 2, 30, client_key="k1")


def test_keys_are_per_team():
    engine = make()
    a, _ = engine.submit("nlp", 1, 30, client_key="k1")
    b, created = engine.submit("vision", 1, 30, client_key="k1")
    assert created and a.id != b.id


@pytest.mark.parametrize("kwargs", [
    dict(gpus=3), dict(gpus=16), dict(estimated_minutes=0),
    dict(priority="urgent"), dict(team=" "),
])
def test_invalid_requests_are_rejected(kwargs):
    engine = make()
    args = dict(team="t", gpus=1, estimated_minutes=30, priority="normal") | kwargs
    with pytest.raises(InvalidJob):
        engine.submit(**args)
    assert engine.jobs == {}


# --- placement and isolation (requirement 2, A8) ---------------------------

def test_same_team_jobs_share_a_node_with_free_gpus():
    engine = make()
    a, _ = engine.submit("vision", 2, 30)
    b, _ = engine.submit("vision", 2, 30)
    assert a.node_id == b.node_id
    assert engine.stats["launches"] == 1


def test_other_teams_never_share_a_node_at_the_same_time():
    engine = make()
    a, _ = engine.submit("vision", 2, 30)
    b, _ = engine.submit("speech", 2, 30)
    assert a.node_id != b.node_id
    assert engine.stats["launches"] == 2


def test_empty_node_is_reused_by_another_team():
    engine = make()
    a, _ = engine.submit("vision", 1, 30, sim_minutes=10)
    engine.advance_to(BOOT + 10 * MIN)  # a finished; node empty but still up
    b, _ = engine.submit("speech", 1, 30)
    assert b.node_id == a.node_id and b.status is JobStatus.RUNNING
    assert engine.stats["launches"] == 1


def test_never_more_than_max_nodes_alive():
    engine = make()
    jobs = [engine.submit(f"team{i}", 1, 30)[0] for i in range(12)]
    assert len(engine.alive_nodes()) == 10
    waiting = [j for j in jobs if j.node_id is None]
    assert len(waiting) == 2 and all(j.status is JobStatus.QUEUED for j in waiting)


# --- provider failures (requirement 2, A12, A13) ---------------------------

def test_capacity_outage_falls_back_to_a_larger_node_type():
    config = replace(CALM, forced_outages=(("gpu-s", 0, 3600),))
    engine = make(provider_config=config)
    job, _ = engine.submit("t", 1, 30)
    assert node_of(engine, job).type == "gpu-m"
    assert engine.stats["capacity_failures"] == 1


def test_outage_of_every_type_keeps_jobs_waiting_then_recovers():
    outage = tuple((t, 0, 1800) for t in ("gpu-s", "gpu-m", "gpu-l"))
    engine = make(provider_config=replace(CALM, forced_outages=outage))
    job, _ = engine.submit("t", 1, 30, sim_minutes=10)
    assert job.status is JobStatus.QUEUED and job.node_id is None
    engine.advance_to(1799)
    assert job.node_id is None  # retried with back-off, no crash
    engine.advance_to(4 * 3600)
    assert job.status is JobStatus.SUCCEEDED


def test_never_ready_node_puts_job_back_in_the_queue():
    engine = make(provider_config=replace(CALM, never_ready_prob=1.0))
    job, _ = engine.submit("t", 1, 30)
    first_node = job.node_id
    engine.advance_to(15 * MIN)
    assert engine.nodes[first_node].state is NodeState.FAILED
    assert job.status is JobStatus.QUEUED and job.submitted_at == 0
    assert job.node_id not in (None, first_node)  # relaunched on a new node
    assert engine.stats["never_ready"] == 1


# --- idle reaper (requirement 3, A10) --------------------------------------

def test_idle_node_is_reaped_after_timeout():
    engine = make(Config(idle_timeout_minutes=10))
    job, _ = engine.submit("t", 1, 30, sim_minutes=20)
    node = node_of(engine, job)
    idle_from = BOOT + 20 * MIN
    engine.advance_to(idle_from + 10 * MIN - 1)
    assert node.state is NodeState.READY
    engine.advance_to(idle_from + 10 * MIN)
    assert node.state is NodeState.TERMINATED and node.ended_at == idle_from + 10 * MIN


def test_idle_timer_resets_when_a_job_arrives():
    engine = make(Config(idle_timeout_minutes=10))
    a, _ = engine.submit("t", 1, 30, sim_minutes=20)
    node = node_of(engine, a)
    engine.advance_to(BOOT + 25 * MIN)  # idle for 5 minutes
    engine.submit("t", 1, 30, sim_minutes=5)  # runs at once on the same node
    engine.advance_to(BOOT + 30 * MIN)  # idle again from here
    engine.advance_to(BOOT + 39 * MIN)
    assert node.state is NodeState.READY
    engine.advance_to(BOOT + 40 * MIN)
    assert node.state is NodeState.TERMINATED


def test_node_is_kept_until_minimum_billing_even_with_zero_timeout():
    engine = make(Config(idle_timeout_minutes=0))
    job, _ = engine.submit("t", 1, 30, sim_minutes=1)
    node = node_of(engine, job)
    engine.advance_to(BOOT + 1 * MIN)
    assert node.state is NodeState.READY  # 6 minutes old, already paid until 10
    engine.advance_to(10 * MIN)
    assert node.state is NodeState.TERMINATED


# --- lifecycle and cancel (requirement 4) ----------------------------------

def test_failed_outcome_from_simulation():
    engine = make()
    job, _ = engine.submit("t", 1, 30, sim_minutes=3, sim_outcome="failed")
    engine.advance_to(BOOT + 3 * MIN)
    assert job.status is JobStatus.FAILED


def test_cancel_while_waiting_for_boot_frees_the_node():
    engine = make()
    job, _ = engine.submit("t", 4, 30)
    node = node_of(engine, job)
    engine.cancel(job.id)
    assert job.status is JobStatus.CANCELLED and job.node_id is None and job.started_at is None
    engine.advance_to(BOOT)
    assert node.state is NodeState.READY and node.team is None and node.idle_since == BOOT


def test_cancel_while_running_frees_gpus_for_the_next_job():
    engine = make(Config(max_nodes=1))
    a, _ = engine.submit("t", 4, 60)
    b, _ = engine.submit("t", 4, 60)
    engine.advance_to(BOOT)
    assert a.status is JobStatus.RUNNING and b.status is JobStatus.QUEUED
    engine.cancel(a.id)
    assert a.status is JobStatus.CANCELLED and a.ended_at == BOOT
    assert b.status is JobStatus.RUNNING and b.node_id == a.node_id


def test_cancel_finished_job_is_rejected():
    engine = make()
    job, _ = engine.submit("t", 1, 30)
    engine.cancel(job.id)
    with pytest.raises(InvalidTransition):
        engine.cancel(job.id)
    with pytest.raises(JobNotFound):
        engine.cancel("j-99999")


def test_client_reports_completion():
    engine = make()
    job, _ = engine.submit("t", 1, 30)
    with pytest.raises(InvalidTransition):
        engine.complete(job.id)  # still waiting for its node
    engine.advance_to(BOOT + 7 * MIN)
    engine.complete(job.id, "failed")
    assert job.status is JobStatus.FAILED and job.ended_at == BOOT + 7 * MIN


# --- fairness, priority, starvation (requirement 5, A16-A19) ---------------

def test_high_priority_goes_first_but_does_not_stop_running_jobs():
    engine = make(Config(max_nodes=1))
    low, _ = engine.submit("a", 8, 60, "low", sim_minutes=30)
    engine.advance_to(BOOT)
    normal, _ = engine.submit("b", 8, 60, "normal")
    high, _ = engine.submit("c", 8, 60, "high")
    assert low.status is JobStatus.RUNNING  # never interrupted
    # 30 minutes later: under an hour, so aging has not raised `normal` yet.
    engine.advance_to(BOOT + 30 * MIN)
    assert high.status is JobStatus.RUNNING and normal.status is JobStatus.QUEUED


def test_fair_share_lets_a_quiet_team_go_before_a_busy_one():
    engine = make(Config(max_nodes=1, policy="fair"))
    engine.submit("vision", 8, 60, sim_minutes=60)
    engine.advance_to(BOOT)
    busy, _ = engine.submit("vision", 8, 60)
    quiet, _ = engine.submit("speech", 8, 60)
    engine.advance_to(BOOT + 60 * MIN)
    assert quiet.status is JobStatus.RUNNING and busy.status is JobStatus.QUEUED


def test_fifo_policy_keeps_submit_order():
    engine = make(Config(max_nodes=1, policy="fifo"))
    engine.submit("vision", 8, 60, sim_minutes=60)
    engine.advance_to(BOOT)
    first, _ = engine.submit("vision", 8, 60)
    second, _ = engine.submit("speech", 8, 60)
    engine.advance_to(BOOT + 60 * MIN)
    assert first.status is JobStatus.RUNNING and second.status is JobStatus.QUEUED


def test_big_job_is_not_starved_by_a_stream_of_small_ones():
    """One node allowed. Team 'small' keeps a 4-GPU node busy with 1-GPU jobs while
    team 'big' waits for 8 GPUs. After 30 minutes, small jobs stop skipping ahead,
    the node drains and is replaced by an 8-GPU node for the big job."""
    engine = make(Config(max_nodes=1, starvation_minutes=30))
    engine.submit("small", 2, 30, sim_minutes=20)  # launches a gpu-m
    big, _ = engine.submit("big", 8, 60, sim_minutes=60)
    t = 0
    late_small = []
    while t < 3 * 3600:
        t += 10 * MIN
        engine.advance_to(t)
        job, _ = engine.submit("small", 1, 15, sim_minutes=20)
        if t >= 30 * MIN:
            late_small.append(job)
    assert big.status in (JobStatus.RUNNING, JobStatus.SUCCEEDED)
    assert all(j.started_at is None or j.started_at >= big.started_at for j in late_small)

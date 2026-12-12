"""Restart safety (requirement 7)."""

import random

import pytest

from broker.clock import SimClock
from broker.models import JobStatus, NodeState
from broker.provider import FakeProvider, ProviderConfig
from broker.store import ProviderStore, open_engine

HOUR = 3600
# Plenty of trouble, so restarts land in the middle of outages, boots and back-offs.
ROUGH = ProviderConfig(outage_prob=0.2, never_ready_prob=0.1)
CALM = ProviderConfig(outage_prob=0.0, fail_prob_normal=0.0, never_ready_prob=0.0,
                      boot_min_seconds=300, boot_max_seconds=300)


def make_jobs(n=150, hours=36, seed=42):
    rng = random.Random(seed)
    jobs = []
    for i in range(n):
        jobs.append(dict(
            t=rng.randrange(hours * HOUR),
            team=rng.choice(["vision", "nlp", "speech", "forecast"]),
            gpus=rng.choice([1, 1, 1, 2, 4, 8]),
            estimated_minutes=rng.choice([15, 30, 60, 120]),
            priority=rng.choice(["low", "normal", "normal", "high"]),
            client_key=f"k{i}",
            sim_minutes=rng.randrange(5, 240),
            sim_outcome=rng.choice(["succeeded"] * 8 + ["failed", "cancelled"]),
        ))
    return sorted(jobs, key=lambda j: j["t"])


JOBS = make_jobs()
END = 60 * HOUR


def drive(engine, store, until):
    """Submit every job due between now and `until`, saving after each request,
    as the HTTP service does. Already-submitted jobs are skipped by their key."""
    for spec in JOBS:
        if engine.now <= spec["t"] <= until:
            engine.advance_to(spec["t"])
            args = {k: v for k, v in spec.items() if k != "t"}
            engine.submit(**args)
            store.save(engine)
    engine.advance_to(until)
    store.save(engine)


def snapshot(engine):
    jobs = sorted((j.id, j.status, j.node_id, j.started_at, j.ended_at) for j in engine.jobs.values())
    nodes = sorted((n.id, n.type, n.state, n.launched_at, n.ended_at) for n in engine.nodes.values())
    return jobs, nodes, round(engine.provider.total_cost(), 9)


def paths(tmp_path, name):
    return tmp_path / f"{name}-broker.db", tmp_path / f"{name}-provider.db"


@pytest.mark.parametrize("stop_at", [6 * HOUR, 13 * HOUR + 17 * 60 + 5, 30 * HOUR])
def test_restart_gives_same_result_as_running_straight_through(tmp_path, stop_at):
    engine, store = open_engine(*paths(tmp_path, "straight"), provider_config=ROUGH)
    drive(engine, store, END)
    expected = snapshot(engine)
    store.close()

    broker_db, provider_db = paths(tmp_path, "restarted")
    engine, store = open_engine(broker_db, provider_db, provider_config=ROUGH)
    drive(engine, store, stop_at)
    in_flight = [j for j in engine.jobs.values() if not j.is_terminal]
    store.close()
    del engine  # the service stops

    engine, store = open_engine(broker_db, provider_db, provider_config=ROUGH)
    assert engine.now == stop_at  # simulated time resumes where it stopped
    drive(engine, store, END)
    store.close()

    assert in_flight, "the restart should happen while jobs are still in flight"
    assert snapshot(engine) == expected
    assert all(j.is_terminal for j in engine.jobs.values())


def test_job_keys_survive_a_restart(tmp_path):
    engine, store = open_engine(*paths(tmp_path, "a"), provider_config=CALM)
    job, _ = engine.submit("nlp", 1, 30, client_key="abc")
    store.save(engine)
    store.close()

    engine, store = open_engine(*paths(tmp_path, "a"), provider_config=CALM)
    again, created = engine.submit("nlp", 1, 30, client_key="abc")
    assert not created and again.id == job.id
    store.close()


def test_node_launched_just_before_a_crash_is_terminated_on_restart(tmp_path):
    engine, store = open_engine(*paths(tmp_path, "a"), provider_config=CALM)
    engine.submit("nlp", 4, 30, client_key="abc")  # provider saves the launch at once
    node_id = engine.provider.alive_node_ids()[0]
    store.close()  # crash: the broker never saved the job

    engine, store = open_engine(*paths(tmp_path, "a"), provider_config=CALM)
    assert engine.jobs == {}
    assert engine.provider.describe(node_id) is NodeState.TERMINATED  # stops billing
    assert engine.stats["orphans_terminated"] == 1
    # The client never got an answer, so it retries with the same key; that now works.
    job, created = engine.submit("nlp", 4, 30, client_key="abc")
    assert created and job.node_id != node_id
    store.close()


def test_node_lost_while_broker_was_down(tmp_path):
    engine, store = open_engine(*paths(tmp_path, "a"), provider_config=CALM)
    running, _ = engine.submit("nlp", 2, 30)
    engine.advance_to(300)
    waiting, _ = engine.submit("nlp", 4, 30)  # needs a second node, still booting
    store.save(engine)
    store.close()
    assert running.status is JobStatus.RUNNING

    # While the broker is down, the provider ends both nodes.
    pstore = ProviderStore(paths(tmp_path, "a")[1])
    provider = FakeProvider(SimClock(300), CALM)
    pstore.load_into(provider)
    pstore.attach(provider)
    for node_id in provider.alive_node_ids():
        provider.terminate_node(node_id)
    pstore.close()

    engine, store = open_engine(*paths(tmp_path, "a"), provider_config=CALM)
    assert engine.jobs[running.id].status is JobStatus.FAILED  # its work was lost
    job = engine.jobs[waiting.id]
    assert job.status is JobStatus.QUEUED and job.node_id is not None  # re-queued and relaunched
    assert engine.stats["nodes_lost"] == 2
    store.close()

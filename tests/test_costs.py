"""Cost report (requirement 6). Hand-worked examples, then the bill-adds-up check."""

import random
from dataclasses import replace

import pytest

from broker.clock import SimClock
from broker.costs import cost_report
from broker.engine import Engine
from broker.models import Config
from broker.provider import FakeProvider, ProviderConfig

MIN = 60
BOOT = 5 * MIN
CALM = ProviderConfig(outage_prob=0.0, fail_prob_normal=0.0, never_ready_prob=0.0,
                      boot_min_seconds=BOOT, boot_max_seconds=BOOT)
ROUGH = ProviderConfig(outage_prob=0.2, never_ready_prob=0.1)


def make(config=None, provider_config=CALM):
    clock = SimClock(0)
    return Engine(clock, FakeProvider(clock, provider_config), config or Config())


def everything(engine):
    return cost_report(engine, -1, engine.now)


def test_one_job_usage_and_idle_by_hand():
    """2-GPU job on a 4-GPU node (4.50/h), runs 60 min. Node: boot 5 min, job 60 min,
    then empty 10 min until reaped. Billed 75 min."""
    engine = make()
    engine.submit("vision", 2, 60, sim_minutes=60)
    engine.advance_to(3 * 3600)
    vision = everything(engine).teams["vision"]
    assert vision.gpu_hours == pytest.approx(2.0)
    assert vision.usage_cost == pytest.approx(2 * 1.0 * 4.50 / 4)  # 2 GPUs, 1 hour
    bill = 4.50 * 75 / 60
    assert vision.idle_cost == pytest.approx(bill - 2.25)  # boot, 2 unused GPUs, empty time
    assert everything(engine).total_cost == pytest.approx(bill)


def test_gap_between_teams_is_paid_by_the_team_that_used_the_node_last():
    """gpu-s (1.00/h). Team a runs 300-900, node empty 900-1200, team b runs 1200-1800,
    then empty until reaped at 2400."""
    engine = make()
    engine.submit("a", 1, 30, sim_minutes=10)
    engine.advance_to(1200)
    engine.submit("b", 1, 30, sim_minutes=10)  # reuses the empty node
    engine.advance_to(3600)
    report = everything(engine)
    a, b = report.teams["a"], report.teams["b"]
    assert a.usage_cost == pytest.approx(600 / 3600)
    assert a.idle_cost == pytest.approx((300 + 300) / 3600)  # boot + gap after its job
    assert b.usage_cost == pytest.approx(600 / 3600)
    assert b.idle_cost == pytest.approx(600 / 3600)  # empty time after its job
    assert report.total_cost == pytest.approx(2400 / 3600)


def test_top_up_to_ten_minute_minimum_goes_to_last_team():
    """One node allowed. Team a's 1-minute job ends at 360. Team b then needs 8 GPUs, so
    a's empty gpu-s is stopped at once to free the slot: alive 6 minutes, billed 10."""
    engine = make(Config(max_nodes=1))
    engine.submit("a", 1, 30, sim_minutes=1)
    engine.advance_to(360)
    engine.submit("b", 8, 30, sim_minutes=30)
    engine.advance_to(3 * 3600)
    a = everything(engine).teams["a"]
    assert a.usage_cost == pytest.approx(60 / 3600)
    assert a.idle_cost == pytest.approx((300 + 240) / 3600)  # boot + top-up from 6 to 10 min


def test_never_ready_node_is_platform_overhead():
    engine = make(provider_config=replace(CALM, never_ready_prob=1.0))
    engine.submit("a", 4, 30)
    engine.advance_to(15 * MIN)
    report = everything(engine)
    assert report.overhead_cost >= 4.50 * 15 / 60
    assert "a" not in report.teams or report.teams["a"].usage_cost == 0


def test_unknown_node_found_after_crash_is_platform_overhead():
    engine = make()
    engine.provider.launch_node("gpu-l")  # the broker never recorded this one
    engine.advance_to(120)
    engine.reconcile_with_provider()
    report = everything(engine)
    assert report.overhead_cost == pytest.approx(8.50 * 600 / 3600)  # minimum charge
    assert report.teams == {}


def random_week(policy="fair", provider_config=ROUGH, seed=3, hours=72, n=250):
    engine = make(Config(policy=policy), provider_config)
    rng = random.Random(seed)
    for t in sorted(rng.randrange(hours * 3600) for _ in range(n)):
        engine.advance_to(t)
        engine.submit(rng.choice(["vision", "nlp", "speech"]), rng.choice([1, 1, 2, 4, 8]),
                      rng.choice([15, 60, 240]), rng.choice(["low", "normal", "high"]),
                      sim_minutes=rng.randrange(1, 300))
    return engine


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_shares_add_up_to_the_provider_bill(seed):
    engine = random_week(seed=seed)
    middle = engine.now  # some nodes still alive and jobs running
    report = everything(engine)
    assert report.total_cost == pytest.approx(report.provider_bill, rel=1e-9)
    assert report.provider_bill == pytest.approx(engine.provider.total_cost(), rel=1e-9)

    engine.run_until_idle()  # finish everything; all top-ups are now due
    report = everything(engine)
    assert engine.alive_nodes() == []
    assert report.total_cost == pytest.approx(engine.provider.total_cost(), rel=1e-9)
    assert middle < engine.now


def test_back_to_back_windows_add_up_to_the_whole():
    engine = random_week()
    engine.run_until_idle()
    cuts = [-1, 10_000, 50_000, 123_457, engine.now]
    parts = [cost_report(engine, a, b) for a, b in zip(cuts, cuts[1:])]
    whole = everything(engine)
    assert sum(p.total_cost for p in parts) == pytest.approx(whole.total_cost, rel=1e-9)
    for team, cost in whole.teams.items():
        assert sum(p.teams[team].gpu_hours for p in parts if team in p.teams) == \
            pytest.approx(cost.gpu_hours, rel=1e-9)

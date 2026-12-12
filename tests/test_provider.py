import pytest

from broker.clock import SimClock
from broker.models import NodeState
from broker.provider import CapacityUnavailable, FakeProvider, ProviderConfig, UnknownNode

# A provider that never fails unless a test asks it to.
CALM = ProviderConfig(outage_prob=0.0, fail_prob_normal=0.0, never_ready_prob=0.0)


def make(config=CALM, now=0):
    clock = SimClock(now)
    return clock, FakeProvider(clock, config)


def test_clock_never_goes_back():
    clock = SimClock(100)
    clock.advance_to(150)
    assert clock.now == 150
    with pytest.raises(ValueError):
        clock.advance_to(149)


def test_node_becomes_ready_after_4_to_8_minutes():
    clock, provider = make()
    for _ in range(50):
        node_id = provider.launch_node("gpu-m")
        ready_at = provider.next_change(node_id)
        assert 240 <= ready_at - clock.now <= 480
        assert provider.describe(node_id) is NodeState.BOOTING
    clock.advance_to(480)
    assert all(provider.describe(n) is NodeState.READY for n in provider.alive_node_ids())


def test_billing_per_second_with_ten_minute_minimum():
    clock, provider = make()
    short = provider.launch_node("gpu-l")  # 8.50 per hour
    long = provider.launch_node("gpu-s")  # 1.00 per hour
    clock.advance_to(120)
    provider.terminate_node(short)  # 2 minutes alive, billed 10
    clock.advance_to(3600)
    provider.terminate_node(long)  # 1 hour alive
    assert provider.node_cost(short) == pytest.approx(8.50 * 600 / 3600)
    assert provider.node_cost(long) == pytest.approx(1.00)
    clock.advance_to(7200)  # billing stopped at termination
    assert provider.total_cost() == pytest.approx(8.50 / 6 + 1.00)


def test_alive_node_is_billed_without_minimum_until_it_ends():
    clock, provider = make()
    node_id = provider.launch_node("gpu-s")
    clock.advance_to(60)
    assert provider.node_cost(node_id) == pytest.approx(1.00 / 60)


def test_never_ready_node_fails_after_15_minutes_and_is_billed_for_them():
    clock, provider = make(ProviderConfig(outage_prob=0.0, fail_prob_normal=0.0, never_ready_prob=1.0))
    node_id = provider.launch_node("gpu-m")
    assert provider.next_change(node_id) == 900
    clock.advance_to(899)
    assert provider.describe(node_id) is NodeState.BOOTING
    clock.advance_to(5000)
    assert provider.describe(node_id) is NodeState.FAILED
    assert provider.node_cost(node_id) == pytest.approx(4.50 * 900 / 3600)
    assert provider.alive_node_ids() == []


def test_forced_outage_fails_only_that_type_and_only_inside_the_window():
    config = ProviderConfig(
        outage_prob=0.0, fail_prob_normal=0.0, never_ready_prob=0.0,
        forced_outages=(("gpu-m", 100, 200),),
    )
    clock, provider = make(config, now=100)
    with pytest.raises(CapacityUnavailable):
        provider.launch_node("gpu-m")
    provider.launch_node("gpu-l")  # other types are fine
    clock.advance_to(200)
    provider.launch_node("gpu-m")  # window over


def test_capacity_failures_come_in_bursts():
    """With default settings, almost all failures fall inside outage slots."""
    clock, provider = make(ProviderConfig())
    failures = in_outage = 0
    for t in range(0, 7 * 24 * 3600, 600):  # one launch every 10 minutes for a week
        clock.advance_to(t)
        try:
            provider.terminate_node(provider.launch_node("gpu-m"))
        except CapacityUnavailable:
            failures += 1
            in_outage += provider.in_outage("gpu-m", t)
    assert failures > 0
    assert in_outage / failures > 0.8


def test_same_seed_gives_same_results():
    def run():
        clock, provider = make(ProviderConfig())
        out = []
        for t in range(0, 48 * 3600, 900):
            clock.advance_to(t)
            try:
                node_id = provider.launch_node("gpu-s")
                out.append((node_id, provider.next_change(node_id)))
            except CapacityUnavailable:
                out.append(None)
        return out

    assert run() == run()


def test_terminate_is_idempotent_and_unknown_node_raises():
    clock, provider = make()
    node_id = provider.launch_node("gpu-s")
    clock.advance_to(700)
    provider.terminate_node(node_id)
    clock.advance_to(800)
    provider.terminate_node(node_id)
    assert provider.node_cost(node_id) == pytest.approx(700 / 3600)
    with pytest.raises(UnknownNode):
        provider.terminate_node("n-9999")

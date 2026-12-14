"""Trace replay (requirement 8): data cleaning and the rules, on the real trace."""

import pytest

from broker.models import Config
from broker.provider import ProviderConfig
from broker.replay import load_trace, parse_utc, percentile, run_replay


@pytest.fixture(scope="module")
def trace():
    return load_trace()


@pytest.fixture(scope="module")
def baseline(trace):
    rows, _ = trace
    return run_replay(rows, Config(), ProviderConfig(seed=1))


def test_offsets_are_converted_to_utc():
    assert parse_utc("2025-03-03T06:29:00+01:00") == parse_utc("2025-03-03T05:29:00Z")
    assert parse_utc("2025-03-04T22:42:00-07:00") == parse_utc("2025-03-05T05:42:00Z")


def test_trace_cleaning(trace):
    rows, info = trace
    assert info.rows_in_file == len(rows) == 494 and not info.unreadable
    assert info.offsets_converted == 15
    assert [r.submitted_at for r in rows] == sorted(r.submitted_at for r in rows)


def test_replay_keeps_the_rules(baseline):
    assert baseline.duplicates == 13
    assert [line for line, _ in baseline.rejected] == [88, 393]  # 3 GPUs and 16 GPUs
    assert sum(len(w) for w in baseline.waits.values()) == 494 - 13 - 2  # every job ran
    assert baseline.max_alive <= 10
    assert baseline.isolation_violations == 0
    assert baseline.bill_matches


def test_percentile_is_nearest_rank():
    values = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert percentile(values, 50) == 5
    assert percentile(values, 90) == 9
    assert percentile(values, 99) == 10

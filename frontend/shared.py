"""Helpers used by every page. The pages call the broker directly (no HTTP)."""

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # so `import broker` works under `streamlit run`

import streamlit as st  # noqa: E402

from broker.clock import SimClock  # noqa: E402
from broker.engine import Engine  # noqa: E402
from broker.models import Config  # noqa: E402
from broker.provider import FakeProvider, ProviderConfig  # noqa: E402
from broker.replay import load_trace  # noqa: E402
from retrieval.evaluate import LOGS  # noqa: E402
from retrieval.index import FailureIndex  # noqa: E402

START = int(datetime(2025, 3, 3, tzinfo=timezone.utc).timestamp())  # Monday of the trace week

# No random failures and a fixed 5-minute boot: easy to follow in a demo.
CALM = ProviderConfig(outage_prob=0.0, fail_prob_normal=0.0, never_ready_prob=0.0,
                      boot_min_seconds=300, boot_max_seconds=300)


def fmt_time(t: int | None) -> str:
    if t is None:
        return ""
    return datetime.fromtimestamp(t, timezone.utc).strftime("%a %H:%M")


def new_engine(config: Config, calm: bool) -> Engine:
    clock = SimClock(START)
    return Engine(clock, FakeProvider(clock, CALM if calm else ProviderConfig()), config)


def get_engine() -> Engine:
    if "engine" not in st.session_state:
        st.session_state.engine = new_engine(Config(), calm=True)
    return st.session_state.engine


def jobs_table(engine: Engine, jobs) -> list[dict]:
    rows = []
    for j in jobs:
        started = j.started_at if j.started_at is not None else engine.now
        rows.append({
            "id": j.id, "team": j.team, "gpus": j.gpus, "priority": j.priority.name.lower(),
            "status": j.status.value, "node": j.node_id or "",
            "submitted": fmt_time(j.submitted_at), "started": fmt_time(j.started_at),
            "wait (min)": round((started - j.submitted_at) / 60, 1),
        })
    return rows


def node_card(engine: Engine, node) -> str:
    """One node as HTML: a square per GPU, filled when in use."""
    used = node.gpus - engine.free_gpus(node)
    squares = "".join(
        f'<span style="display:inline-block;width:16px;height:16px;margin:2px;border:2px solid #ff4a1c;'
        f'background:{"#ff4a1c" if i < used else "transparent"}"></span>'
        for i in range(node.gpus)
    )
    cost = engine.provider.node_cost(node.id)
    return (f'<div style="border:1px solid #8884;border-radius:8px;padding:10px;margin-bottom:10px">'
            f'<b>{node.id}</b> · {node.type} · {node.state.value}<br>{squares}<br>'
            f'<small>team: {node.team or "none (empty)"} · cost so far {cost:.2f}</small></div>')


@st.cache_resource
def load_index() -> FailureIndex:
    return FailureIndex.from_jsonl(LOGS)


@st.cache_data
def load_rows():
    return load_trace()

"""Replay: run the trace week with two settings, A and B, and compare."""

import shared  # noqa: F401  (puts the repo on sys.path)

import pandas as pd
import streamlit as st

from broker.models import Config
from broker.provider import ProviderConfig
from broker.replay import percentile, run_replay
from shared import load_rows

st.set_page_config(page_title="Replay", layout="wide")
st.title("Replay the trace week")
st.write("479 real-looking jobs from five teams, replayed through the broker in simulated time. "
         "Pick two settings and compare. Lower cost and waits are better.")


@st.cache_data(show_spinner="Replaying the week...")
def replay(policy: str, idle: int, aging: int, seed: int):
    rows, _ = load_rows()
    config = Config(policy=policy, idle_timeout_minutes=idle, aging_minutes=aging)
    return run_replay(rows, config, ProviderConfig(seed=seed))


def settings(col, name: str, default_policy: str) -> tuple:
    col.subheader(name)
    policy = col.radio("Queue policy", ["fair", "fifo"], index=["fair", "fifo"].index(default_policy),
                       key=f"policy{name}", horizontal=True)
    idle = col.slider("Idle timeout (minutes)", 0, 30, 10, key=f"idle{name}")
    aging = col.select_slider("Aging: one priority level per", [30, 60, 120, 240], 60, key=f"aging{name}")
    seed = col.number_input("Provider seed", 1, 100, 1, key=f"seed{name}")
    return policy, idle, aging, int(seed)


def headline(r) -> dict:
    w = r.all_waits
    return {
        "Total cost": r.total_cost,
        "Idle share %": 100 * r.idle_cost / r.total_cost,
        "Wait p50 (min)": percentile(w, 50),
        "Wait p90 (min)": percentile(w, 90),
        "Started within 10 min %": 100 * sum(x <= 10 for x in w) / len(w),
    }


with st.form("settings"):
    ca, cb = st.columns(2)
    a_args = settings(ca, "A", "fair")
    b_args = settings(cb, "B", "fifo")
    st.form_submit_button("Run replay")

a, b = replay(*a_args), replay(*b_args)
ha, hb = headline(a), headline(b)

# --- headline numbers ---------------------------------------------------------
for name, h in (("A", ha), ("B", hb)):
    cols = st.columns(len(h) + 1)
    cols[0].markdown(f"### {name}")
    for col, (label, value) in zip(cols[1:], h.items()):
        delta = None if name == "A" else f"{value - ha[label]:+.1f}"
        higher_is_better = label.startswith("Started")
        col.metric(label, f"{value:,.1f}", delta, delta_color="normal" if higher_is_better else "inverse")

# --- per team -----------------------------------------------------------------
st.subheader("Per team")
rows = []
for team in sorted(a.waits, key=lambda t: -len(a.waits[t])):
    row = {"team": team, "jobs": len(a.waits[team])}
    for name, r in (("A", a), ("B", b)):
        w = r.waits[team]
        row[f"{name} p50"] = round(percentile(w, 50), 1)
        row[f"{name} p90"] = round(percentile(w, 90), 1)
        row[f"{name} within 10 min %"] = round(100 * sum(x <= 10 for x in w) / len(w))
        row[f"{name} cost"] = round(r.team_costs[team]["total"], 2)
    rows.append(row)
table = pd.DataFrame(rows)
st.dataframe(table, hide_index=True)
st.caption("Wait p90: 90% of the team's jobs started within this many minutes.")
st.bar_chart(table.set_index("team")[["A p90", "B p90"]], stack=False)

# --- data cleaning ------------------------------------------------------------
_, info = load_rows()
st.caption(f"Data cleaning: {info.rows_in_file} rows in the file; {info.offsets_converted} times converted to UTC; "
           f"{info.out_of_order} out-of-order rows sorted; {a.duplicates} duplicate rows kept once; "
           f"{len(a.rejected)} rows rejected (3 or 16 GPUs). In every run: at most {max(a.max_alive, b.max_alive)} "
           f"nodes alive, {a.isolation_violations + b.isolation_violations} times two teams shared a node.")

"""Sandbox: submit jobs, move the clock, watch nodes and costs change."""

import shared  # noqa: F401  (puts the repo on sys.path)

import pandas as pd
import streamlit as st

from broker.costs import cost_report
from broker.errors import BrokerError
from broker.models import Config
from shared import START, fmt_time, get_engine, jobs_table, new_engine, node_card

st.set_page_config(page_title="Sandbox", layout="wide")
st.title("Sandbox")

# --- settings ---------------------------------------------------------------
with st.sidebar:
    st.header("Settings")
    policy = st.radio("Queue policy", ["fair", "fifo"],
                      format_func=lambda p: "Fair share" if p == "fair" else "First come, first served")
    idle = st.slider("Idle timeout (minutes)", 0, 30, 10)
    max_nodes = st.slider("Node limit", 1, 10, 10)
    calm = st.toggle("Calm provider (no failures, 5-minute boot)", value=True)
    if st.button("Reset sandbox", key="reset"):
        config = Config(policy=policy, idle_timeout_minutes=idle, max_nodes=max_nodes)
        st.session_state.engine = new_engine(config, calm)
        st.rerun()
    st.caption("Settings take effect when you press Reset.")

engine = get_engine()

# --- clock --------------------------------------------------------------------
cols = st.columns([2, 1, 1, 1, 1])
cols[0].metric("Simulated time (UTC)", fmt_time(engine.now))
for col, minutes in zip(cols[1:4], (5, 15, 60)):
    if col.button(f"+{minutes} min", key=f"adv{minutes}"):
        engine.advance_to(engine.now + minutes * 60)
        st.rerun()
if cols[4].button("Run until idle", key="idle"):
    engine.run_until_idle()
    st.rerun()
s = engine.stats
st.caption(f"Launches {s['launches']} · capacity failures {s['capacity_failures']} · "
           f"never-ready {s['never_ready']} · nodes stopped when idle {s['reaped']}")

# --- submit -------------------------------------------------------------------
with st.form("submit"):
    c = st.columns(4)
    team = c[0].text_input("Team", "vision")
    gpus = c[1].number_input("GPUs (1, 2, 4 or 8)", 1, 16, 1)
    estimate = c[2].number_input("Estimated minutes", 1, 10_000, 60)
    priority = c[3].selectbox("Priority", ["normal", "high", "low"])
    c = st.columns(3)
    runs = c[0].number_input("Actually runs (minutes)", 1, 10_000, 45)
    outcome = c[1].selectbox("Ends as", ["succeeded", "failed", "cancelled"])
    key = c[2].text_input("Idempotency key (optional)")
    if st.form_submit_button("Submit job"):
        try:
            job, created = engine.submit(team, int(gpus), int(estimate), priority, client_key=key or None,
                                         sim_minutes=int(runs), sim_outcome=outcome)
            st.success(f"Created {job.id}" if created else f"Same key and request: returned existing {job.id}")
        except BrokerError as e:
            st.error(f"{type(e).__name__}: {e.args[0]}")

if st.button("Add a sample burst: six 1-GPU vision jobs and one 8-GPU platform job", key="burst"):
    for _ in range(6):
        engine.submit("vision", 1, 30, "normal", sim_minutes=25)
    engine.submit("platform", 8, 60, "high", sim_minutes=50)
    st.rerun()

# --- nodes --------------------------------------------------------------------
st.subheader("Nodes")
alive = engine.alive_nodes()
if not alive:
    st.info("No nodes are rented. Submit a job to launch one.")
grid = st.columns(4)
for i, node in enumerate(alive):
    grid[i % 4].markdown(node_card(engine, node), unsafe_allow_html=True)

# --- queue and jobs -----------------------------------------------------------
left, right = st.columns(2)
left.subheader("Queue")
left.dataframe(jobs_table(engine, engine.queue()), hide_index=True)
right.subheader("All jobs")
right.dataframe(jobs_table(engine, sorted(engine.jobs.values(), key=lambda j: j.id, reverse=True)),
                hide_index=True)

active = [j.id for j in engine.jobs.values() if not j.is_terminal]
if active:
    c = st.columns([3, 1])
    pick = c[0].selectbox("Cancel a job", active)
    if c[1].button("Cancel", key="cancel"):
        engine.cancel(pick)
        st.rerun()

# --- cost ---------------------------------------------------------------------
st.subheader("Cost so far")
report = cost_report(engine, START - 1, engine.now).to_dict()
if report["teams"]:
    st.dataframe(report["teams"], hide_index=True)
    shares = pd.DataFrame({t["team"]: {"usage": t["usage_cost"], "idle": t["idle_cost"]}
                           for t in report["teams"]}).T
    st.bar_chart(shares)
st.caption(f"Platform overhead {report['platform_overhead_cost']:.2f}. "
           f"Total {report['total_cost']:.2f}, provider's bill {report['provider_bill']:.2f}: "
           "the team shares always add up to the bill.")

"""Home page. Run with:  uv run --group frontend streamlit run frontend/app.py"""

import streamlit as st

st.set_page_config(page_title="GPU job broker", layout="wide")

st.title("GPU job broker")
st.write(
    "Teams submit GPU jobs. The broker puts them on rented cloud machines (nodes), "
    "never mixing two teams on one machine, rents and returns machines to balance waiting "
    "against cost, and charges every cent of the bill to a team. Time is simulated, "
    "so a week of jobs replays in about a second."
)
st.code(
    "teams --submit--> [ job broker: queue, placement, idle reaper, cost report ] --launch/terminate--> fake cloud\n"
    "                                   |                                          <--ready / failed---\n"
    "                            simulated clock",
    language=None,
)

st.subheader("Pages")
st.markdown(
    "- **Sandbox**: submit jobs, move the clock, watch nodes boot, fill and get stopped, and see each team's cost.\n"
    "- **Replay**: run the real trace week with two different settings and compare waits and cost.\n"
    "- **Failure search**: ask about a failure, or paste a log, and get similar past failures and their fixes."
)
st.caption("The code, tests and design notes are in the repository's README.md and PLAN.md.")

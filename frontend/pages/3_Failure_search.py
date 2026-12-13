"""Failure search: a question or a pasted log in, similar past failures and fixes out."""

import shared  # noqa: F401  (puts the repo on sys.path)

import streamlit as st

from retrieval.evaluate import QUESTION_SETS, load_questions
from shared import load_index

st.set_page_config(page_title="Failure search", layout="wide")
st.title("Failure search")
st.write("Describe a failed job in your own words, or paste its log. You get the most similar past "
         "failures and how they were fixed, or nothing if there is no confident match.")

PASTED_LOG = ("INFO epoch 3 started\nDEBUG heartbeat ok\n"
              "torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 1.50 GiB")
examples = ["(write your own)"] + [q["query"] for q in load_questions(QUESTION_SETS["labelled (brief)"])]
examples.append(PASTED_LOG)

choice = st.selectbox("Start from an example", examples,
                      format_func=lambda q: "Pasted log: CUDA out of memory" if q == PASTED_LOG else q)
text = st.text_area("Question or log", "" if choice == examples[0] else choice, height=120)
k = st.slider("How many results", 1, 10, 5)

if text.strip():
    found = load_index().search(text, k=k)
    if found.matched_concepts:
        st.caption("Recognised: " + ", ".join(c.replace("_", " ") for c in found.matched_concepts))
    if not found.results:
        st.info("No confident match. Nothing in the past failures looks like this.")
    for i, r in enumerate(found.results):
        with st.expander(f"{r['id']} · team {r['team']} · score {r['score']:.2f}", expanded=i == 0):
            st.markdown(f"**Fix:** {r['resolution']}")
            if "suggested_resolution" in r:
                st.warning(f"No fix was recorded. Suggested from similar failures (inferred): "
                           f"{r['suggested_resolution']}")
            if "conflicting_resolutions" in r:
                st.warning("The same log was also recorded with a different fix: "
                           + "; ".join(r["conflicting_resolutions"]))
            st.markdown("**Lines that mattered**")
            st.code("\n".join(r["cause_lines"]) or "(none)", language=None)
            st.markdown("**Full log** (secrets redacted)")
            st.code(r["log"], language=None)

# Plan: Streamlit UI for the GPU job broker

## Why

The broker works through code, tests and an HTTP API, but there is nothing to *show* someone. A small Streamlit app lets a non-technical viewer:

- submit jobs and watch nodes boot, fill and get stopped;
- see what each team pays;
- replay the trace week with different settings;
- try the failure search.

It is optional and separate from the graded submission: its own folder, its own dependency group.

## Approach

- **Call the engine directly, not through the HTTP API.** One process, simpler to read, easy to host. The API is unchanged.
- **Keep the sandbox in `st.session_state`,** in memory, one per browser tab. "Reset" rebuilds it. No SQLite in the UI.
- **One extra dependency, `streamlit`,** in the uv group `frontend`. The main install and tests are unaffected.
- **No logic is copied into the UI.** Every number comes from `broker/` or `retrieval/`.
- **Plain widgets only:** built-in tables, metrics and charts; no classes, no custom JavaScript. Each page is about 60–120 lines.

## What is reused

| Need | From |
|---|---|
| Engine, clock, provider | `broker/engine.py`, `broker/clock.py`, `broker/provider.py` |
| Settings | `Config` in `broker/models.py` |
| Errors to show | `broker/errors.py` |
| Cost report | `cost_report` in `broker/costs.py` |
| Replay | `load_trace`, `run_replay`, `percentile` in `broker/replay.py` |
| Search | `FailureIndex` in `retrieval/index.py`; example questions from `retrieval/evaluate.py` |

## Pages

1. **Sandbox.** Sidebar settings (policy, idle timeout, node limit, calm provider, Reset). Clock with +5/+15/+60 minutes and "run until idle". Submit form with errors shown inline. A demo burst button. Node cards (one square per GPU). Queue and job tables, cancel. Cost per team, with a check that the shares add up to the provider's bill.
2. **Replay.** Settings A and B side by side. Headline metrics with B's difference from A. Per-team waits and cost, a p90 chart, and a data-cleaning note.
3. **Failure search.** Text area, examples, k slider. Recognised concepts, "no confident match", and each result in an expander: fix, inferred or conflicting fixes, the lines that mattered, the redacted log.

## Checks

- `tests/test_frontend.py` runs every page with `AppTest`, clicks the demo burst and advances the clock, and runs one search that matches and one that must not.
- By hand: the replay page with fair share against FIFO, seed 1, matches `results/replay_report.md`.

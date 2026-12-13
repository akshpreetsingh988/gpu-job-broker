# Web UI (Streamlit)

A small web UI for showing the broker to someone. It calls the broker's Python code directly, in one process, so there's no API server to start.

## Run it

```bash
uv sync --group frontend
uv run --group frontend streamlit run frontend/app.py
```

It opens at http://localhost:8501. Without uv: `pip install -r requirements.txt -r frontend/requirements.txt`, then `streamlit run frontend/app.py`.

## Pages

| Page | What you can do |
|---|---|
| **Sandbox** | Submit jobs, move the simulated clock, and watch nodes boot, fill up and get stopped when idle. See what each team pays. Try the error cases: 3 GPUs is rejected; reusing an idempotency key with a different request gives a conflict. "Add a sample burst" fills it with demo jobs. |
| **Replay** | Replay the trace week with two settings, A and B (policy, idle timeout, aging, provider seed), and compare cost and waits, overall and per team. Each run takes a second or two and is cached. |
| **Failure search** | Type a question or paste a log. You get similar past failures with their fixes, or "no confident match". |

The sandbox lives in memory, one per browser tab. **Reset** in the sidebar starts it again with the chosen settings. "Calm provider" turns off random failures and fixes the boot at 5 minutes, which makes demos easy to follow; turn it off to see capacity failures and back-off.

## Tests

```bash
uv run --group frontend pytest -q tests/test_frontend.py
```

These run every page with Streamlit's `AppTest` and check that nothing raises. Without the `frontend` group, the test file is skipped.

## Files

- `app.py`: home page.
- `shared.py`: helpers used by every page (engine in session state, tables, node cards, cached index and trace).
- `pages/`: one file per page.
- `PLAN.md`: how the UI was planned.

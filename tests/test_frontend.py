"""Smoke tests for the Streamlit pages. Skipped unless the `frontend` group is installed:

    uv run --group frontend pytest -q tests/test_frontend.py
"""

import sys
from pathlib import Path

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

FRONT = Path(__file__).resolve().parent.parent / "frontend"
sys.path.insert(0, str(FRONT))  # pages import `shared` from here, as under `streamlit run`


def run(page: str) -> AppTest:
    at = AppTest.from_file(str(FRONT / page), default_timeout=120)
    at.run()
    assert not at.exception, at.exception
    return at


@pytest.mark.parametrize("page", ["app.py", "pages/1_Sandbox.py", "pages/2_Replay.py", "pages/3_Failure_search.py"])
def test_page_runs(page):
    run(page)


def test_sandbox_burst_then_advance():
    at = run("pages/1_Sandbox.py")
    at.button(key="burst").click().run()
    at.button(key="adv5").click().run()
    assert not at.exception
    engine = at.session_state["engine"]
    assert len(engine.alive_nodes()) == 7  # six 1-GPU nodes and one 8-GPU node
    assert all(n.state.value == "ready" for n in engine.alive_nodes())


def test_search_finds_and_refuses():
    at = run("pages/3_Failure_search.py")
    at.text_area[0].set_value("container killed with exit code 137").run()
    assert any("F9" in e.label or "F00" in e.label for e in at.expander)
    at.text_area[0].set_value("how do I rename my team").run()
    assert any("No confident match" in i.value for i in at.info)

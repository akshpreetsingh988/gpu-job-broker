"""HTTP API (requirement 9), through FastAPI's test client."""

import pytest
from fastapi.testclient import TestClient

from broker.api import create_app, parse_time
from broker.provider import ProviderConfig
from broker.store import open_engine
from retrieval.evaluate import LOGS
from retrieval.index import FailureIndex

START = "2025-03-03T00:00:00Z"
CALM = ProviderConfig(outage_prob=0.0, fail_prob_normal=0.0, never_ready_prob=0.0,
                      boot_min_seconds=300, boot_max_seconds=300)


INDEX = FailureIndex.from_jsonl(LOGS)


def open_client(tmp_path):
    engine, store = open_engine(tmp_path / "broker.db", tmp_path / "provider.db",
                                provider_config=CALM, start_time=parse_time(START))
    return TestClient(create_app(engine, store, INDEX))


@pytest.fixture
def client(tmp_path):
    with open_client(tmp_path) as c:
        yield c


def submit(client, key=None, **body):
    data = dict(team="vision", gpus=2, estimated_minutes=60) | body
    headers = {"Idempotency-Key": key} if key else {}
    return client.post("/jobs", json=data, headers=headers)


def test_submit_get_and_run(client):
    r = submit(client, simulated_minutes=30)
    assert r.status_code == 201
    job = r.json()
    assert job["status"] == "queued" and job["node_id"] and job["submitted_at"] == START

    client.post("/clock/advance", json={"minutes": 5})
    assert client.get(f"/jobs/{job['id']}").json()["status"] == "running"
    client.post("/clock/advance", json={"to": "2025-03-03T00:35:00Z"})
    done = client.get(f"/jobs/{job['id']}").json()
    assert done["status"] == "succeeded" and done["ended_at"] == "2025-03-03T00:35:00Z"
    assert done["wait_seconds"] == 300


def test_idempotency_over_http(client):
    first = submit(client, key="abc")
    again = submit(client, key="abc")
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    conflict = submit(client, key="abc", gpus=4)
    assert conflict.status_code == 409 and conflict.json()["error"] == "IdempotencyConflict"
    assert len(client.get("/jobs").json()) == 1


@pytest.mark.parametrize("body", [
    dict(gpus=3), dict(gpus=16), dict(priority="urgent"), dict(estimated_minutes=0), dict(team=""),
])
def test_bad_requests_get_422(client, body):
    assert submit(client, **body).status_code == 422


def test_unknown_job_is_404(client):
    assert client.get("/jobs/j-404").status_code == 404
    assert client.post("/jobs/j-404/cancel").status_code == 404


def test_cancel_and_complete(client):
    a = submit(client).json()
    b = submit(client).json()
    r = client.post(f"/jobs/{a['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert client.post(f"/jobs/{a['id']}/cancel").status_code == 409  # already ended

    assert client.post(f"/jobs/{b['id']}/complete").status_code == 409  # not running yet
    client.post("/clock/advance", json={"minutes": 10})
    r = client.post(f"/jobs/{b['id']}/complete", json={"outcome": "failed"})
    assert r.status_code == 200 and r.json()["status"] == "failed"


def test_queue_and_nodes(client):
    for team in ["a", "b", "c"]:
        submit(client, team=team, gpus=8)
    nodes = client.get("/nodes").json()
    assert len(nodes) == 3 and all(n["type"] == "gpu-l" and n["state"] == "booting" for n in nodes)
    queue = client.get("/queue").json()
    assert [q["position"] for q in queue] == [1, 2, 3]

    client.post("/clock/advance", json={"minutes": 5})
    nodes = client.get("/nodes").json()
    assert all(n["state"] == "ready" and n["free_gpus"] == 0 for n in nodes)
    assert client.get("/queue").json() == []


def test_cost_report(client):
    submit(client, simulated_minutes=60)  # 2 GPUs on a gpu-m (4.50/h)
    client.post("/clock/advance", json={"minutes": 180})
    report = client.get("/reports/cost").json()
    vision = report["teams"][0]
    assert vision["team"] == "vision" and vision["gpu_hours"] == 2.0
    assert report["total_cost"] == report["provider_bill"] == round(4.50 * 75 / 60, 4)

    early = client.get("/reports/cost", params={"end": "2025-03-03T00:05:00Z"}).json()
    assert early["total_cost"] == round(4.50 * 5 / 60, 4)  # only the boot time so far


def test_clock_cannot_go_back_and_needs_one_argument(client):
    assert client.post("/clock/advance", json={"to": "2025-03-02T00:00:00Z"}).status_code == 409
    assert client.post("/clock/advance", json={}).status_code == 422
    assert client.post("/clock/advance", json={"minutes": 1, "to": START}).status_code == 422


def test_failure_search(client):
    r = client.post("/failures/search", json={"query": "container killed with exit code 137", "k": 3})
    body = r.json()
    assert r.status_code == 200 and body["confident_match"]
    assert len(body["results"]) == 3 and "out_of_memory" in body["matched_concepts"]
    assert all(set(x) >= {"id", "resolution", "log", "score"} for x in body["results"])

    none = client.post("/failures/search", json={"query": "how do I rename my team"}).json()
    assert none == {"results": [], "matched_concepts": [], "confident_match": False}
    assert client.post("/failures/search", json={"query": "x", "k": 0}).status_code == 422


def test_state_survives_restarting_the_service(tmp_path):
    with open_client(tmp_path) as client:
        job = submit(client, key="k", simulated_minutes=60).json()
        client.post("/clock/advance", json={"minutes": 10})

    with open_client(tmp_path) as client:  # a new process on the same files
        assert client.get("/clock").json()["now"] == "2025-03-03T00:10:00Z"
        assert client.get(f"/jobs/{job['id']}").json()["status"] == "running"
        assert submit(client, key="k", simulated_minutes=60).status_code == 200
        client.post("/clock/advance", json={"minutes": 120})
        assert client.get(f"/jobs/{job['id']}").json()["status"] == "succeeded"
        assert client.get("/reports/cost").json()["total_cost"] > 0

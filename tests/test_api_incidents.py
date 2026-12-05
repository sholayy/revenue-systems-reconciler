"""
HTTP integration tests for the Increment 3 endpoints.

They drive the FastAPI app with a TestClient, overriding the request session
to the transactional test database, and prove that a run triggered over HTTP
produces records the read endpoints return correctly — plus the error cases a
reviewer expects: a missing episode, a malformed id, pagination, filtering, and
an idempotent re-run.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

import api.main as main


@pytest.fixture
def client(db_session):
    """A TestClient whose request session is the transactional test session,
    so writes roll back with the fixture and never hit the dev database."""
    def _override_get_db():
        yield db_session

    main.app.dependency_overrides[main.get_db] = _override_get_db
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def test_trigger_run_then_read_back(client):
    # Trigger a run; it persists evidence and rebuilds incidents.
    resp = client.post("/runs")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "completed"
    assert body["created"] is True
    assert body["incident_keys"] > 0

    # List the incidents the run produced.
    listing = client.get("/incidents").json()
    assert listing["total"] > 0
    assert len(listing["incidents"]) == listing["total"] <= 200
    episode = listing["incidents"][0]
    assert episode["incident_key"]  # grouping key is present on every row

    # Fetch one episode's full evidence trail by its UUID.
    detail = client.get(f"/incidents/{episode['id']}")
    assert detail.status_code == 200
    d = detail.json()
    assert d["id"] == episode["id"]
    assert d["incident_key"] == episode["incident_key"]
    assert "occurrences" in d and isinstance(d["occurrences"], list)
    assert "resolution" in d and "verification" in d


def test_rerun_is_idempotent_over_http(client):
    first = client.post("/runs").json()
    second = client.post("/runs").json()
    assert first["created"] is True
    assert second["created"] is False
    assert second["run_id"] == first["run_id"]


def test_unknown_episode_returns_404(client):
    resp = client.get(f"/incidents/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_malformed_episode_id_returns_422(client):
    resp = client.get("/incidents/not-a-uuid")
    assert resp.status_code == 422


def test_pagination_and_state_filter(client):
    client.post("/runs")

    page = client.get("/incidents", params={"limit": 1}).json()
    assert len(page["incidents"]) <= 1
    assert page["limit"] == 1

    filtered = client.get("/incidents", params={"state": "open"}).json()
    assert all(inc["state"] == "open" for inc in filtered["incidents"])


def test_demo_seed_over_http_builds_readable_trail(client):
    # Seeding over HTTP produces the demonstration history, and the read
    # endpoints return the full evidence trail a reviewer walks: the operator's
    # claim note, the independent verification, and the disagreement values.
    seed = client.post("/demo/seed")
    assert seed.status_code == 200
    body = seed.json()
    assert body["runs"] == 3
    assert body["episodes"] >= 7

    listing = client.get("/incidents", params={"limit": 200}).json()
    corrected = next(i for i in listing["incidents"] if i["state"] == "corrected")
    contradicted = next(i for i in listing["incidents"] if i["claim_contradicted"])

    hero = client.get(f"/incidents/{corrected['id']}").json()
    assert hero["resolution"]["note"]
    assert hero["verification"]["actor"] != hero["resolution"]["actor"]
    assert hero["occurrences"][0]["concept"] == "contract_value"
    assert str(hero["occurrences"][0]["sf_value"]) == "480000"

    contra = client.get(f"/incidents/{contradicted['id']}").json()
    assert contra["state"] == "open"
    assert contra["resolution"]["contradicted"] is True
    assert contra["verification"] is None


def test_demo_seed_is_idempotent_over_http(client):
    first = client.post("/demo/seed").json()
    second = client.post("/demo/seed").json()
    assert first["episodes"] == second["episodes"]
    assert first["hero_incident_key"] == second["hero_incident_key"]

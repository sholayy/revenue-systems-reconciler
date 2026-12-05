"""
Tests for the demonstration seed (db/demo_seed.py).

The seed exists to give the API and dashboard a real, legible incident
history. These tests pin the story it tells so it cannot silently drift into
something that no longer demonstrates the lifecycle: one correction that held
and was verified, one claim the evidence contradicted, and a backlog of
still-open discrepancies. They run against the transactional test session, so
nothing touches the dev database.
"""
from __future__ import annotations

import pytest

from db import reads
from db.demo_seed import seed_demo


@pytest.fixture
def seeded(db_session):
    summary = seed_demo(db_session, tenant_id="demo")
    return db_session, summary


def _by_key(session, key_substring):
    page = reads.list_incidents(session, tenant_id="demo", limit=200)
    for inc in page["incidents"]:
        if key_substring in inc["incident_key"]:
            return inc
    raise AssertionError(f"No incident matching {key_substring!r}")


def test_seed_reports_three_runs(seeded):
    _, summary = seeded
    assert summary["runs"] == 3
    assert summary["episodes"] >= 7  # the detected discrepancies become episodes


def test_hero_is_corrected_and_verified(seeded):
    session, summary = seeded
    hero = _by_key(session, "OPP-010|field_discrepancy|contract_value")
    assert hero["state"] == "corrected"      # closed by an observed fix
    assert hero["claim_contradicted"] is False
    assert hero["clean_count"] == 2          # two clean runs; sustains at 3

    detail = reads.get_incident(session, tenant_id="demo", episode_id=hero["id"])
    # The operator's claim and an independent verification are both present.
    assert detail["resolution"] is not None
    assert detail["resolution"]["note"]      # the human story is exposed
    assert detail["verification"] is not None
    assert detail["verification"]["actor"] != detail["resolution"]["actor"]
    # The detection carries the actual disagreement, not just a flag.
    first = detail["occurrences"][0]
    assert str(first["sf_value"]) == "480000"
    assert str(first["ns_value"]).startswith("500000")


def test_contradicted_claim_stays_open(seeded):
    session, _ = seeded
    contra = _by_key(session, "OPP-012|missing_record")
    assert contra["state"] == "open"
    assert contra["claim_contradicted"] is True

    detail = reads.get_incident(session, tenant_id="demo", episode_id=contra["id"])
    assert detail["resolution"] is not None            # a fix was claimed
    assert detail["resolution"]["contradicted"] is True
    assert detail["verification"] is None              # nothing held to verify
    assert len(detail["occurrences"]) == 3             # detected on every run


def test_seed_is_idempotent(db_session):
    first = seed_demo(db_session, tenant_id="demo")
    second = seed_demo(db_session, tenant_id="demo")
    assert first["episodes"] == second["episodes"]
    assert first["occurrences"] == second["occurrences"]
    # No duplicate episodes accumulate across reseeds.
    page = reads.list_incidents(db_session, tenant_id="demo", limit=500)
    assert page["total"] == second["episodes"]

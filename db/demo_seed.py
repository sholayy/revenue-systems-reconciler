"""
Seed a legible, end-to-end incident history for the demonstration tenant.

Why this exists
---------------
A single reconciliation run can only ever produce *open* incidents: every
discrepancy is seen once, nothing has been resolved, and nothing has been
observed to hold. The part of this system that is actually worth showing is
the lifecycle after detection, which is the evidence-backed thesis:

  - a correction an operator *claims*, that a later clean run confirms and a
    second person independently verifies  (a fix that held), versus
  - a correction an operator *claims*, that the very next run contradicts
    because the discrepancy is still there  (a fix that did not hold).

Telling that story needs more than one run over time plus the operator
events in between. This module builds exactly that, deterministically, so
the API and the dashboard have something real to read. It is demonstration
scaffolding, not part of the reconciliation engine: it drives the same
persistence path a production ingester would, it does not shortcut it.

The scenario (tenant ``demo``)
------------------------------
Three runs at three daily cutoffs over the bundled exports. Between the
first two runs an operator records two resolution claims. Only the real fix
changes the data:

  - OPP-010 contract_value: Salesforce $480k vs NetSuite $500k.
    Run 1 detects the mismatch. The operator corrects NetSuite to the
    approved $480k and records it. Runs 2 and 3 see a match, so the episode
    closes to *corrected* and a second person verifies the claim. (It needs
    a third consecutive clean run to reach *sustained*; the dashboard says
    so rather than overstating the state.)
  - OPP-012 missing from NetSuite. Run 1 detects it. The operator claims the
    handoff was re-fired, but the project still never lands in NetSuite, so
    runs 2 and 3 keep detecting it. The claim is *contradicted* by evidence.

Every other field mismatch in the fixtures stays open across all three runs:
a realistic unresolved backlog, not a staged empty state.
"""
from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone

import pandas as pd
from sqlalchemy import delete, select

import config
import reconcile
import rules
from db.ingest import persist_run
from db.models import (
    classification_decisions,
    concept_evaluations,
    incident_occurrences,
    incidents,
    observations,
    reconciliation_runs,
    resolution_events,
    run_expected_evaluations,
    run_input_manifest,
    verification_events,
)
from db.projection import rebuild_incidents
from db.writes import insert_resolution_event, insert_verification_event

DEFAULT_TENANT = "demo"

# Three daily cutoffs. The dashboard narrates these as consecutive mornings.
_T1 = datetime(2026, 10, 28, 10, 0, tzinfo=timezone.utc)
_T2 = datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc)
_T3 = datetime(2026, 10, 30, 10, 0, tzinfo=timezone.utc)

# The operator acts after run 1 and before run 2; verification lands after run 3.
_RESOLVED_AT = _T1 + timedelta(hours=12)
_VERIFIED_AT = _T3 + timedelta(hours=1)

# The one data change that represents a real fix: NetSuite's figure for
# OPP-010 is corrected to the approved Salesforce value between run 1 and 2.
_HERO_OPP = "OPP-010"
_HERO_NS_ID = "NS-OPP-010"
_HERO_CORRECTED_VALUE = 480000  # matches Salesforce contract_value_usd
_CONTRADICTED_OPP = "OPP-012"

# Delete order: every tenant-scoped table, children before parents, so the
# reset leaves no dangling foreign keys. ruleset_concepts is shared reference
# data (not tenant-scoped) and is reused across runs, so it stays.
_RESET_ORDER = (
    incident_occurrences,
    incidents,
    verification_events,
    resolution_events,
    classification_decisions,
    concept_evaluations,
    run_expected_evaluations,
    run_input_manifest,
    observations,
    reconciliation_runs,
)


def _reset(session, tenant_id: str) -> None:
    """Remove the tenant's runs, evidence, projection, and operator events so
    a reseed produces one clean story instead of stacking on the last one."""
    for table in _RESET_ORDER:
        session.execute(delete(table).where(table.c.tenant_id == tenant_id))
    session.flush()


def _corrected_netsuite_bytes(base_ns_bytes: bytes) -> bytes:
    """Return the NetSuite export with OPP-010's engagement value corrected to
    the approved figure. The change is made on the raw CSV so the stored input
    hash differs from run 1's, which is what makes it a genuinely new run."""
    df = pd.read_csv(io.BytesIO(base_ns_bytes), dtype=str)
    mask = df["ns_project_id"] == _HERO_NS_ID
    df.loc[mask, "engagement_value"] = str(_HERO_CORRECTED_VALUE)
    out = io.StringIO()
    df.to_csv(out, index=False)
    return out.getvalue().encode("utf-8")


def _build_joined(sf_bytes: bytes, ns_bytes: bytes, mapping: dict) -> pd.DataFrame:
    """Join two exports exactly the way a real run does: normalize the columns
    through the shared config, then outer-join on the shared key. Building the
    frame from bytes keeps the seed on the same code path as production."""
    sf_df = pd.read_csv(io.BytesIO(sf_bytes))
    ns_df = pd.read_csv(io.BytesIO(ns_bytes))
    sf_df, ns_df = config.normalize_dataframes(sf_df, ns_df, mapping)
    shared_key = mapping["shared_key"]["salesforce"]
    return reconcile.join_records(sf_df, ns_df, shared_key)


def _incident_key_for(session, tenant_id: str, opportunity_id: str) -> str:
    """Read back the incident_key a run's decision stored for an opportunity,
    rather than reconstructing it. The resolution must carry the exact key the
    projector groups on, so reading the persisted value removes any chance of
    the seed and the engine disagreeing on how a key is spelled."""
    key = session.execute(
        select(classification_decisions.c.incident_key)
        .where(
            classification_decisions.c.tenant_id == tenant_id,
            classification_decisions.c.opportunity_id == opportunity_id,
        )
        .limit(1)
    ).scalar_one_or_none()
    if key is None:
        raise RuntimeError(
            f"No classification decision found for {opportunity_id}; the seed "
            "expected this opportunity to be detected on run 1."
        )
    return key


def seed_demo(session, *, tenant_id: str = DEFAULT_TENANT) -> dict:
    """Build the demonstration tenant's three-run incident history.

    Idempotent: it resets the tenant first, so calling it twice leaves the
    same state. Returns a summary the caller (the API, a test) can assert on.
    """
    cfg = config.load_config()
    mapping = cfg.mapping
    contract = cfg.contract

    base_sf_bytes = reconcile.SALESFORCE_CSV.read_bytes()
    base_ns_bytes = reconcile.NETSUITE_CSV.read_bytes()
    corrected_ns_bytes = _corrected_netsuite_bytes(base_ns_bytes)

    _reset(session, tenant_id)

    # Run 1: the exports as they first arrived. Both incidents are detected.
    joined_1 = _build_joined(base_sf_bytes, base_ns_bytes, mapping)
    persist_run(
        session, joined=joined_1, contract=contract, run_timestamp=_T1,
        salesforce_bytes=base_sf_bytes, netsuite_bytes=base_ns_bytes,
        tenant_id=tenant_id, started_at=_T1,
    )
    session.flush()

    # The operator's two claims, recorded after run 1. Read the real keys back
    # from run 1's decisions so they match what the projector groups on.
    hero_key = _incident_key_for(session, tenant_id, _HERO_OPP)
    contradicted_key = _incident_key_for(session, tenant_id, _CONTRADICTED_OPP)

    hero_actor = "Devon Walsh (RevOps)"
    hero_resolution_id = insert_resolution_event(
        session, tenant_id=tenant_id, incident_key=hero_key, actor=hero_actor,
        resolved_at=_RESOLVED_AT, recorded_at=_RESOLVED_AT,
        note=("Corrected the NetSuite engagement value to the approved $480k. "
              "Root cause: the ERP amount was keyed before the nightly CRM "
              "sync ran, so the stale figure stuck."),
    )
    insert_resolution_event(
        session, tenant_id=tenant_id, incident_key=contradicted_key,
        actor="RevOps Automation", resolved_at=_RESOLVED_AT, recorded_at=_RESOLVED_AT,
        note=("Re-fired the opportunity-to-project handoff flow for the "
              "API-approved deal."),
    )
    session.flush()

    # Runs 2 and 3: OPP-010 now matches (the fix held); OPP-012 is still
    # missing (the claim did not hold).
    joined_2 = _build_joined(base_sf_bytes, corrected_ns_bytes, mapping)
    persist_run(
        session, joined=joined_2, contract=contract, run_timestamp=_T2,
        salesforce_bytes=base_sf_bytes, netsuite_bytes=corrected_ns_bytes,
        tenant_id=tenant_id, started_at=_T2,
    )
    session.flush()

    joined_3 = _build_joined(base_sf_bytes, corrected_ns_bytes, mapping)
    persist_run(
        session, joined=joined_3, contract=contract, run_timestamp=_T3,
        salesforce_bytes=base_sf_bytes, netsuite_bytes=corrected_ns_bytes,
        tenant_id=tenant_id, started_at=_T3,
    )
    session.flush()

    # A second person independently confirms the OPP-010 fix. The contradicted
    # incident gets no verification: there is nothing holding to confirm.
    insert_verification_event(
        session, tenant_id=tenant_id, resolution_event_id=hero_resolution_id,
        resolution_actor=hero_actor, actor="Sam Patel (Finance)",
        verified_at=_VERIFIED_AT, recorded_at=_VERIFIED_AT,
        note="Confirmed $480k matches the signed order form and booked ARR.",
    )
    session.flush()

    summary = rebuild_incidents(
        session, tenant_id=tenant_id, contract=contract,
        now=datetime.now(timezone.utc),
    )
    return {
        "tenant_id": tenant_id,
        "runs": 3,
        "hero_incident_key": hero_key,
        "contradicted_incident_key": contradicted_key,
        **summary,
    }


if __name__ == "__main__":
    # Populate the dev database directly: python -m db.demo_seed
    from db.session import get_session

    with get_session() as s:
        result = seed_demo(s)
    print("Seeded demonstration tenant:")
    for key, value in result.items():
        print(f"  {key}: {value}")

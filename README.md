# Revenue Systems Reconciler

Salesforce holds the commercial version of a deal and NetSuite holds the delivery and finance version. They drift. A contract value reads $480k in one and $500k in the other, an owner goes stale, a project never gets opened after the deal closes. Nobody notices until delivery bills the wrong amount or a VP's forecast is wrong, and by then it is a cleanup, not a catch.

Most tools stop at the alert. This one records whether a claimed fix actually held on the next run, and flags the ones that did not. That is the difference between catching the same problem every week and retiring it.

The engine compares the two systems, classifies every disagreement against a documented SOP, proposes the correct value or routes it to a named owner, and tags a root cause so the weekly rollup points at the fix that removes the most incidents. It proposes corrections and never writes to a live system. The metric that matters is how few preventable discrepancies the business keeps creating, not how many the engine catches.

[→ Live dashboard](https://raw.githack.com/sholayy/revenue-systems-reconciler/main/output/dashboard.html) · one run against the mock data in `/data/`.

![System flow map](docs/flowmap.png)

Blue is built and automated. Amber is built but routed to a person. Grey dashed is not yet wired into the flow above. Inputs are CSV snapshots, not live APIs.

## The pitch

> It reconciles the commercial and delivery versions of a deal across Salesforce and NetSuite, and it proves whether a claimed fix actually held instead of just re-alerting.

The longer version: sales and delivery run on different systems, the same deal lives in both, and they drift. Salesforce says the contract is $480k, NetSuite says $500k, or a project never gets opened after the deal closes. Nobody catches it until delivery bills the wrong number or the forecast is off, and by then it is a cleanup. This engine compares the two against a written SOP, proposes the right value or routes it to an owner, and tags a root cause. The part that matters most is that it does not just alert: when someone records a fix, the next run checks whether it held and a second person verifies it, so a real fix is told apart from a claim that quietly failed. It never writes to live systems, by design, because authorizing a change to finance data is a human call. The goal is not catching more errors. It is the business creating fewer of them.

## How it works

Reconciliation is one stage of a five-stage loop: prevent, detect, resolve, eliminate the cause, verify. The engine owns detect, proposes for resolve, and tags a root cause so eliminate has a target. A quiet week is a signal, not proof a fix held.

Every disagreement lands in one bucket with one action:

| Bucket | When | Action |
| --- | --- | --- |
| `owned_field` | SOP names one system as owner | propose the owner's value |
| `shared_field` | shared field, one side fresher | propose the newer value |
| `contract_gap` | SOP has not decided who owns it | flag for policy review |
| `missing_record` | present in one system only | flag; the engine never auto-creates |
| `below_threshold` | change too recent to trust | hold, recheck next run |

Each discrepancy also carries a root cause: `policy_ambiguity`, `workflow_gap`, `ownership_or_sync_gap`, `sync_lag_or_process_gap`, or `pending_stabilization`.

Three outputs for three readers: Slack for the daily nudge, a weekly rollup of incidents by root cause, and an always-on dashboard for audit. Resolutions still happen in Salesforce. The tools point at the work; they do not replace it.

## Evidence layer

A clean run is positive proof that the two systems agree, not the absence of a flag. The engine records every expected comparison as `MATCH`, `MISMATCH`, `INSUFFICIENT_EVIDENCE`, or `NOT_EVALUATED`, plus `BOTH_PRESENT` or `ONE_SIDE` for record presence. A run hashes its inputs and writes the full set of expected comparisons before it evaluates anything, then it completes only when every one has a result.

Four operations stay separate on purpose: detect a discrepancy, establish its cause, authorize a correction, and verify it held. Authorizing a write to a live system is a human decision, so it has no code path. A mismatch proves the records differ, not which one is right.

The schema, migration, write path, and the incident-lifecycle projection on top (operator claim, independent verification, sustained correction) are built and tested. The projection is a rebuildable, deterministic view over the evidence. Increment 3 drives a run end to end (evidence, completion, projection rebuild) in one transaction, makes a repeated run idempotent, and exposes the result over an API, so the dashboard reads live incident history rather than a flat file. See `docs/decisions/0006-incident-lifecycle-and-classification-decisions.md` and `docs/decisions/0007-operational-persistence-and-read-api.md`.

## Built vs designed

Built: the SOP classifier and chronology rules (`rules.py`), the batch runner (`reconcile.py`), handoff eligibility (`handoff/`), a FastAPI service (`api/`), a seeded synthetic data generator, the PostgreSQL event store and evidence layer (Alembic migrations 0001 and 0002), the incident-lifecycle projection (migration 0003, `lifecycle.py`, `db/projection.py`), the operational persistence and read API that drives a run end to end and serves the result (migration 0004, `db/ingest.py`, `db/reads.py`, `POST /runs`, `GET /incidents`), the API-driven incident dashboard (`api/static/dashboard.html`), the batch dashboard, and the weekly rollup. 198 tests, the database ones against PostgreSQL 16.

Designed, not built: a write-back layer with `proposed → applied → failed` tracking, and an orchestration layer for live webhooks.

Not in scope: real Salesforce or NetSuite integration, API authentication, and role-based control over who edits the SOP.

## Run the incident dashboard

The API serves the dashboard at `/` and the JSON it reads. The dashboard is a client of the API, not a flat file: it fetches incident episodes and renders their lifecycle.

```bash
# 1. Point at a local Postgres and bring the dev database to the latest schema.
#    This creates all 13 tables (evidence, projection, operator events).
export DATABASE_URL="postgresql+psycopg2://deal_desk:deal_desk_dev@localhost:5432/deal_desk"
ALEMBIC_DATABASE_URL="$DATABASE_URL" alembic upgrade head

# 2. Start the API. It serves the dashboard at / and the /incidents endpoints.
uvicorn api.main:app

# 3. Build the demonstration incident history (or click "Reseed demo data" in the page).
#    Three runs over the bundled exports: one correction that held and was verified,
#    one claimed fix the next run contradicted, and a backlog of open discrepancies.
curl -X POST http://localhost:8000/demo/seed

# 4. Open the dashboard and the API docs.
open http://localhost:8000/        # the incident dashboard
open http://localhost:8000/docs    # the OpenAPI UI for every endpoint
```

Step 1 migrates; step 2 serves; step 3 writes the demo lifecycle to the database; step 4 shows it. The static preview linked at the top is a one-run export of the batch dashboard, so it loads without a database; this live dashboard shows the full incident history over time.

## Known limits

- No write-back. The engine proposes; a human or a future write-back layer acts.
- Recency is a weak signal for financial fields. A newer record timestamp does not prove the value itself changed. The real fix is an authoritative contract version with effective dates, which makes reconciliation a safety net rather than the decider.
- Single-tenant demo. The schema carries `tenant_id` and enforces tenant isolation at the database; the demo data uses one tenant.
- Simulated clock. `contract.yaml` pins `simulated_now` so runs and tests are reproducible.
- No API auth. Local development only.
- The demo incident history is seeded (`db/demo_seed.py`): three runs over the bundled exports, plus the operator claim and verification events a live deployment would receive from people. It is demonstration scaffolding on the same persistence path a production ingester would use, not part of the engine.

## Design notes

- The SOP lives in two files: `contracts.md` for people, `contract.yaml` for the code. Non-engineers change policy without touching Python.
- `rules.py` does no I/O, so the API, the batch runner, and the tests all apply the same SOP without pulling in CSV or HTML code.
- Persistence thresholds are per bucket (1h for fields, 24h for missing records). A field edit should propagate in minutes, but opening a delivery project after approval can take a day.

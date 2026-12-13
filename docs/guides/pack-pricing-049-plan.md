# Pack pricing: proposed 049 delta

Design only. The deployed schema remains `048_pack_inventory`. The isolated
`core.domain.pack_pricing` function has no authority to enable a policy.

## Storage and audit

Add these columns to each tenant's `inventory_pack_groups`, not to `skus`:

| Column | Contract |
| --- | --- |
| `bottle_pricing_mode` | text, not null, default `LEGACY`, check membership in `LEGACY`, `EXPLICIT_ONLY`, `ALLOW_CASE_FALLBACK`, `NO_BOTTLE_SALE` |
| `pricing_policy_revision` | bigint, not null, default 0, check nonnegative |
| `pricing_policy_updated_by` | nullable UUID, authenticated actor of last change |
| `pricing_policy_updated_at` | nullable timestamptz, database time of last change |

Require legacy rows to have revision zero and no last editor/time. All other
rows require positive revision and both audit fields. Keep original binding
creator and creation time intact. No derived unit prices, stock conversions,
order rewrites or historical price backfills. Existing group uniqueness suffices.

Enforce the two row shapes above in a single validated CHECK. Existing and new
groups start at `LEGACY/0`; owners may select only the three non-legacy modes.
Before opt-in, show the owner which dormant overrides would become effective,
including customer, currency, amount and resulting source. Require explicit
acceptance bound to the group, target mode, policy and both SKU revisions.
Refresh the preview if any of these changed. Never expose it to other buyers.

## Write and replay contract

1. Derive the tenant and actor from current authenticated context, verify the
   schema and call `StaffManagementService.require_owner` even for replays.
   Scope the request key digest by operation, tenant and group. Serialize that
   digest with a transaction advisory lock before reading the prior event.
2. Match tenant, group (`subject_id`), event type and digest. Compare an intent
   fingerprint covering the verified actor, target mode, expected revisions and
   accepted preview. Return the original result on a match, reject conflicting
   reuse and fail closed on duplicate rows. Do this before stale-version checks.
3. For new requests take complete catalog locks in existing order, lock the
   group, re-read the binding and check expected versions. A same-mode save
   changes neither version nor editor/time and appends no change event. A
   delayed no-op retry with a stale expected revision must not reapply a mode.
   If exact no-op receipt replay is required, authorize separate durable request
   receipts rather than creating fictitious change events.
4. On a real transition increment once; never recycle versions or return to
   `LEGACY` (fallback/1 -> disabled/2 -> fallback/3). Set the verified owner
   and DB timestamp. In the same transaction and session call `audit` with
   `pack_pricing_policy_changed`, group UUID, old/new modes and revisions,
   request digest and fingerprint. The existing table supplies tenant, actor,
   event ID and time. Roll back both writes on either failure. Do not log raw
   keys, customer lists, prices, credentials or tokens.

Reuse `public.staff_stock_audit_events` from 043, not a new audit table. Its
append helper provides neither authorization nor deduplication. The shared app
role has SELECT across tenants without RLS. Any future read must verify the
current owner, force tenant, group and event-type predicates, and project only
approved fields; never return raw JSON. Regression-test employee and foreign
tenant access, including pagination and cache separation.

For defense in depth seek separate approval for partial unique indexes scoped
to this event type on `(tenant_id, subject_id, details->>'key_digest')` and
`(tenant_id, subject_id, details->>'new_revision')`. Require non-null group and
canonical non-null JSON values for this event type; NULL can evade uniqueness.
Preflight duplicates, migration authority on the public table and catalog
readiness checks. Do not edit 043. Without indexes the guarantee depends on
every writer following the same locking protocol. No general audit uniqueness
constraint is appropriate for unrelated staff events.

## Migration and readiness

1. Create a separate revision descending from `048_pack_inventory` and separate
   reusable policy DDL/checks. Do not mutate 048 or the constants it imports.
   Follow 048's migration authority, registration/schema identity, tenant owner
   and scoped role checks, including the supported development schema. Preflight
   unexpected column shapes, duplicate registrations and table lock budget.
2. Existing groups and new bindings start in `LEGACY`. Verify counts, binding
   keys, `LEGACY/0` with null editor/time, and unchanged stock, prices and sales
   records before and after upgrade.
   Test empty and populated tenants, missing tables, invalid constraints and
   interrupted upgrade on isolated PostgreSQL 16.
3. In `backend/scripts/bootstrap_tenant_schema.py` verify the new head, then
   install policy fields after group creation. Check them independently of the
   existing group table check. Compare fresh and upgraded catalogs.
4. In `backend/scripts/runtime_readiness_gate.py` require the new head, existing
   inventory checks, exact types/defaults/nullability, validated checks, audit
   capability and minimum grants in every served tenant. Fail closed on drift.

## Activation and rollback

Keep owner writes disabled through schema upgrade and reader rollout. Drain
incompatible API processes, workers and in-flight writers before migration if
they require the exact 048 head. Require a deployment-level minimum reader
version fence before the first opt-in, not just a check in the new code: an old
reader ignores bottle bans. Test that a stale instance cannot serve orders.
Before activation, rollback only to a build compatible with the installed head.
After activation, freeze policy edits, block affected new sales if necessary,
retain policies, audit and snapshots, and roll forward or restore a policy-aware
build. Never drop fields or reset to `LEGACY` to recover availability.

## Integration sequence after separate authorization

1. Implement schema, provisioning, audit, readiness and rollout gates first.
2. Batch-load verified tenant bindings, active units and the bound retailer's
   prices. Reject duplicate active rows. Resolve currency from registration.
   Build `PackPrices` from persisted policy only. Reuse complete sorted SKU
   then product locks before any group or price writes. Never add a sibling SKU
   lock after inventory locks. Keep inventory allocation independent.
3. Apply one resolver to catalog, merchant pricing, bulk and quote paths. Validate
   full-order limits across groups. Preserve separate case and bottle lines.
   Sign versioned conversion dependencies in context; compare the whole basis
   on submission and draft confirmation, even after same-price ABA. Preserve
   ordinary economic comparison and committed replay fingerprints.
4. Enforce bans on new sales, reorder and unconfirmed drafts including negotiation
   offers, acceptance and confirmation. Do not reprice negotiated amounts or
   confirmed orders, payments, receipts or returns. Test legacy tokens, explicit
   re-consent, tenant isolation and failures with no economic writes.
5. Add owner preview, explicit policy selection, independent price removal and
   retailer source labels. Run two-session lock tests in both directions, mixed
   versions, rollback drills and historical amount regression before activation.

## Future boundaries

Keep pricing independent of inventory opening, reservations and movements.
A future third level would require explicit unit relationships, unambiguous
conversion paths and versioned provenance per step, not an implicit chain of
stock operations. Future owner-authorized unit rounding must specify currency,
increment, direction and version in the quote basis. Until separately approved,
reject non-exact division. Order settlement rounding and cash write-offs are
separate financial decisions. No generalized rule engine is required here.

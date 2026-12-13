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

Owners can choose only the three non-legacy modes. Preview previously dormant
customer overrides before opt-in. Check expected policy and both SKU revisions
under locks. On actual policy change increment revision exactly once, including
changes back to an earlier mode. Preserve the same version on a no-op. In the
same transaction record tenant, group, old/new mode and revision, actor, time
and request ID in a durable audit trail. Last-editor columns alone are not a
history. Verify the existing audit sink supports atomic append before enabling
writes; if not, obtain approval for a tenant event table unique on group and
revision. Audit failure must roll back the edit.

## Migration and readiness

1. Create a separate revision descending from `048_pack_inventory` and separate
   reusable policy DDL/checks. Do not mutate 048 or the constants it imports.
   Follow 048's migration authority, registration/schema identity, tenant owner
   and scoped role checks, including the supported development schema. Preflight
   unexpected column shapes, duplicate registrations and table lock budget.
2. Existing groups and new bindings start in `LEGACY`. Verify counts, binding
   keys and unchanged stock, prices and sales records before and after upgrade.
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

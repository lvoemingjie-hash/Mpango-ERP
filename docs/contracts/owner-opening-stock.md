# Owner opening stock

For an active workspace with a verified Owner and no other enabled internal
employees, **Home → Record first opening stock** opens a dedicated command.
The Owner selects a SKU, enters a positive quantity and a reason, and reviews
the selling unit and before/after balances. The confirmation explains that no
other person is reviewing the count and that the tenant is responsible for it.
For a team, the page points to **Stock approval settings** if the direct option
is unavailable. A named approver must be eligible and different from the
requester on the normal approval path.

### API and records

- `GET /api/v1/inventory/opening-stock/{sku_id}?quantity=5` checks eligibility
  and returns a preview with SKU, selling unit/pack, decimal strings for the
  quantity and before/after, and the current stock, policy and staff authority
  revisions. It does not post stock or create an approval request.
- `POST /api/v1/inventory/opening-stock/{sku_id}` requires `Idempotency-Key` and
  a JSON body with `quantity` (decimal string), `reason`, and the preview's
  `expected_stock_revision`, `expected_policy_version` and
  `expected_authz_revision`. The server checks the current Owner, personnel,
  policy and birth evidence in the posting transaction. If the response is
  uncertain, use the original key and body to recover the committed receipt.
  `replayed: true` identifies that historical receipt; it is not a current
  balance. Changing the body with the same key yields a conflict.
- One successful transaction changes on-hand, preserves reserved, records an
  `opening_stock` movement and an `owner_opening_stock_recorded` audit event,
  and saves the receipt. The logs label the movement as having no independent
  review. Corrections add their own traceable movement under the existing policy.

### Migration and continuity

Drain application writers and tenant provisioning before migrating
`046_staff_credential_recovery` to `047_owner_opening_stock`. The forward-only
migration adds `opening_stock_records` and its tenant-local guards; it does not
backfill eligibility or alter existing balances, movements or requests.
Fresh tenant bootstrap installs the same catalog. Only native catalog creation
or adding packaging can establish evidence, using the newly inserted SKU and
its newly inserted zero stock row in that transaction. Compatibility SKU creation,
imports, demo data, unknown history and stock returned to zero do not qualify.

Unconsumed evidence can survive a clean application restart on the same host,
PostgreSQL cluster/database, and private queue state volume. The opening-stock
witness (`.opening-stock-continuity.json` in `EXPORT_DIR`) binds the epoch to the
queue generation that used it. Continuity requires the previous closed receipt
already verified by the queue and a matching witness, database and storage.
Prior builds without a witness, missing or unmatched evidence, or a supervised
restore start a fresh epoch; do not transfer the witness when restoring. Later
normal restarts on the restored target can carry only the target's own epoch.
The journal and recorded receipts remain unchanged. Verify recovery through the existing
[supervised restore runbook](ops_runbooks.md#53-supervised-restore-handoff-local-candidate).

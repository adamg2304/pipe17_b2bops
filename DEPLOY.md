# Auto-deploy from GitHub (Cloud Run Jobs)

Pushing to `main` now redeploys the Cloud Run Jobs automatically via
`.github/workflows/deploy-cloud-run.yml`. No more manual `gcloud` from Cloud Shell.

- Track A `pipe17-airtable-sync`, Track B `hubspot-pipe17-orders`, the inventory sync
  `pipe17-hubspot-inventory`, the reconcile sweep `pipe17-airtable-sync-reconcile`, and the
  parcel-tracking job `pipe17-parcel-tracking` all redeploy on any push to `main` that
  touches `*.py`, `Dockerfile`, `requirements.txt`, `assets/**`, or the workflow itself.
- You can also deploy on demand: repo → **Actions** → **Deploy Cloud Run Jobs** →
  **Run workflow**, and pick `both`, `track-a`, `track-b`, `inventory`, `reconcile`,
  `parcel-tracking`, or `repair`.
- The env vars and `--set-secrets` in the workflow ARE the canonical job config
  (from the handoff §7). Each deploy replaces the job's env/secrets with exactly
  those values, so change config by editing the workflow, not the job in the console
  (a console edit is overwritten on the next deploy).
- Schedulers are untouched — they invoke whatever the latest deployed job is, so the
  30-min cadence keeps working across deploys.

## One-time setup (run once, in Cloud Shell / any authed gcloud)

This uses **Workload Identity Federation**, so GitHub authenticates to GCP with a
short-lived token and there is no service-account key to store or rotate. Run it
once as a project owner. Copy-paste block:

```bash
PROJECT_ID=pipe17-b2bops
REPO=adamg2304/pipe17_b2bops          # owner/repo
PROJECT_NUM=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
SA=gh-deployer@$PROJECT_ID.iam.gserviceaccount.com

# 1. Enable the APIs the deploy needs.
gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com iamcredentials.googleapis.com \
  secretmanager.googleapis.com --project "$PROJECT_ID"

# 2. Deployer service account + the roles a --source deploy needs.
gcloud iam service-accounts create gh-deployer --project "$PROJECT_ID" \
  --display-name "GitHub Actions Cloud Run deployer" || true
# Wait for the new account to propagate before binding roles to it, so the
# first binding doesn't race ahead with a "does not exist" error.
until gcloud iam service-accounts describe "$SA" --project "$PROJECT_ID" >/dev/null 2>&1; do
  echo "waiting for $SA to propagate..."; sleep 5
done
for ROLE in roles/run.admin roles/cloudbuild.builds.editor \
            roles/artifactregistry.writer roles/storage.admin \
            roles/iam.serviceAccountUser roles/logging.viewer; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member "serviceAccount:$SA" --role "$ROLE" --condition=None
done

# 3. Let the deployer read the 5 secrets the jobs reference.
for S in pipe17-api-key airtable-pat pipe17-api-key-us pipe17-api-key-ca pipe17-catalog-key hubspot-token; do
  gcloud secrets add-iam-policy-binding "$S" --project "$PROJECT_ID" \
    --member "serviceAccount:$SA" --role roles/secretmanager.secretAccessor
done

# 4. Workload Identity pool + GitHub OIDC provider (locked to this one repo).
gcloud iam workload-identity-pools create github-pool \
  --project "$PROJECT_ID" --location global --display-name "GitHub Actions" || true
gcloud iam workload-identity-pools providers create-oidc github-provider \
  --project "$PROJECT_ID" --location global \
  --workload-identity-pool github-pool \
  --display-name "GitHub OIDC" \
  --issuer-uri "https://token.actions.githubusercontent.com" \
  --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository" \
  --attribute-condition "assertion.repository=='$REPO'" || true

# 5. Allow that repo's tokens to impersonate the deployer SA.
POOL=projects/$PROJECT_NUM/locations/global/workloadIdentityPools/github-pool
gcloud iam service-accounts add-iam-policy-binding "$SA" --project "$PROJECT_ID" \
  --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/$POOL/attribute.repository/$REPO"

# 6. Print the two values you paste into GitHub secrets.
echo "GCP_WORKLOAD_IDENTITY_PROVIDER=$POOL/providers/github-provider"
echo "GCP_DEPLOY_SERVICE_ACCOUNT=$SA"
```

Then in GitHub: repo → **Settings → Secrets and variables → Actions → New repository
secret**, add both values printed by step 6:

- `GCP_WORKLOAD_IDENTITY_PROVIDER`
- `GCP_DEPLOY_SERVICE_ACCOUNT`

That's it. The next push to `main` (or a manual **Run workflow**) deploys.

## Inventory sync job (pipe17-hubspot-inventory)

Pushes current Pipe17 **Available** into the HubSpot product library
(`inventory_us` / `inventory_ca` / `inventory_total`) so Sales/Loncom see live
stock when quoting. Read-only from Pipe17; writes only HubSpot product properties.
Touches no deals, orders, or the order/shipment sync.

- **First deploy ships `DRY_RUN=true`** (set in the workflow). It logs the computed
  per-product US/CA/total and writes nothing. Confirm the numbers in the logs, then
  flip to live by changing `--set-env-vars=DRY_RUN=true` → `DRY_RUN=false` for the
  inventory step in `deploy-cloud-run.yml` and pushing.
- Spot-check one SKU without scanning the whole catalog: **Actions → Run Cloud Run
  Job → `pipe17-hubspot-inventory`**, args `main_inventory_sync.py,--sku,11-01-00-40`.
- Reads with `PIPE17_INVENTORY_READ_KEY` (bound to `pipe17-catalog-key` in the
  deploy) — the B2B order-channel keys are not authorized for `/inventory` or
  `/locations` (403), so the inventory job uses the broader catalog-scoped key.
- Region split: each Pipe17 location is classified US/CA by its `address.country`
  (read live from `/locations`), so new warehouses need no code change. A base SKU's
  availability sums across its whole version family (bare base + every `-V` variant),
  bucketed purely by warehouse country — so stock on any version counts. The channel
  Channel-SKU alias is NOT used here (it only governs which version an order draws).
  `inventory_total = inventory_us + inventory_ca` (MX/BR excluded).
- **Freshness stamp:** every run sets `inventory_last_synced_at` (HubSpot datetime) on
  every product it matched to Pipe17, changed or not. Unchanged products get a
  stamp-only write. Disable with `HS_INVENTORY_SYNCED_AT_PROP=""`.
- **Alerting:** a crashed run posts `INVENTORY SYNC FAILED` to Slack (the job now binds
  `SLACK_WEBHOOK_URL`). A job that never runs can't alert, so the daily reconcile
  heartbeat also posts the newest stamp and flags it STALE when it is older than
  `INVENTORY_STALE_HOURS` (default 3).

### Scheduler (hourly)

The two existing jobs are driven by Cloud Scheduler entries that call the Cloud Run
Jobs run API with an OIDC token from the invoker SA. Add one for the inventory job
the same way (run once; reuse the invoker SA the other two schedulers already use):

```bash
PROJECT_ID=pipe17-b2bops
REGION=europe-west1
PROJECT_NUM=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
INVOKER_SA=$(gcloud scheduler jobs describe pipe17-airtable-sync-schedule \
  --location "$REGION" --project "$PROJECT_ID" \
  --format='value(httpTarget.oidcToken.serviceAccountEmail)')   # same SA as Track A/B

gcloud scheduler jobs create http pipe17-hubspot-inventory-schedule \
  --project "$PROJECT_ID" --location "$REGION" \
  --schedule="0 * * * *" --time-zone="Etc/UTC" \
  --uri="https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_NUM/jobs/pipe17-hubspot-inventory:run" \
  --http-method=POST \
  --oauth-service-account-email="$INVOKER_SA" \
  --oauth-token-scope="https://www.googleapis.com/auth/cloud-platform"
```

(If the existing schedulers use `--oidc-*` flags instead, mirror those — the point is
the same invoker SA and a `0 * * * *` cadence.)

**The invoker SA needs `roles/run.invoker` on THIS job.** The grant is per job, not
project-wide, so a scheduler pointing at a new job fails with status code 7
(PERMISSION_DENIED) until it is added. Nothing shows in the job's executions list when
that happens; only `gcloud scheduler jobs describe` shows the error. This is what kept
the inventory schedule (`pipe17-hubspot-inventory-20m`) from ever running between
2026-10-06 and 2026-11-09:

```bash
gcloud run jobs add-iam-policy-binding pipe17-hubspot-inventory \
  --project pipe17-b2bops --region europe-west1 \
  --member "serviceAccount:pipe17-sync-invoker@pipe17-b2bops.iam.gserviceaccount.com" \
  --role roles/run.invoker
```

Verify a scheduled run actually starts the job: `RUN BY` in
`gcloud run jobs executions list --job pipe17-hubspot-inventory ...` should show the
invoker SA, not `gh-deployer`.

If the scheduler already exists on the old 20-min cadence, just update it in place:

```bash
gcloud scheduler jobs update http pipe17-hubspot-inventory-schedule \
  --project pipe17-b2bops --location europe-west1 --schedule="0 * * * *"
```

## Parcel tracking job (pipe17-parcel-tracking)

Reads Pipe17 **fulfillments** and, for parcel shipments on orders that go to Airtable,
advances the Airtable shipment **Status → In-Transit** (forward-only) and writes the
**parcel tracking number(s)** to `Parcel Tracking Number`. This restores the Skubana
behavior: a parcel shipment flips to In-Transit with tracking as soon as the carrier label
exists, instead of sitting at "Processing". Reads Pipe17, writes only the Airtable
Shipments table; touches no orders, no HubSpot, no Track A/B.

A shipment is updated only when all of these hold:

- **Its order goes to Airtable.** The ORDER carries the `Airtable` tag now. The
  fulfillment's own tags are a snapshot from when it was created, so a shipment from an
  order tagged later (inventory-hold release) is judged by the order, not the fulfillment.
  The job reads every fulfillment in the window plus the Airtable-tagged orders updated in
  the same window (a new fulfillment updates its order, so both land in the window).
- **It shipped UPS** (`PARCEL_CARRIERS`, default `ups`). DHL / FedEx are off by default: on
  Airtable orders they are mostly consolidated freight PROs (one number on several orders).
- **The tracking came from the 3PL integration** (`PARCEL_FULFILLMENT_INTEGRATIONS`, default
  `ac2828fbaa3d2a0e` = Flexe). Fulfillments from any other source are ignored.
- **Its Airtable row already exists**, found by SR ID. The job never creates a row.

Status is only ever advanced, never dragged back (reuses Track A's guard; parity asserted in
`selftest_parcel_tracking.py`), and a re-run with nothing new writes nothing.

- **Live-test one order** without scanning the window: **Actions → Run Cloud Run Job →
  `pipe17-parcel-tracking`**, args `main_parcel_tracking.py,--ext-order-id,#BE66021836346`
  (add `,--dry-run` to force a dry run).
- **Backfill a wider window**: same workflow, env
  `PARCEL_TRACKING_LOOKBACK_MINUTES=58000` (about 40 days), task timeout `1800s`.
- Reads with `PIPE17_API_KEY` (bound to `pipe17-api-key`), the same key Track A uses for
  `/shipments`. If Pipe17 ever scopes `/fulfillments` to a different key, set
  `PIPE17_FULFILLMENT_READ_KEY`.
- `PARCEL_TRACKING_LOOKBACK_MINUTES` (default 120) is the window; keep it comfortably wider
  than the scheduler cadence so a late run never drops a shipment.
- To override a list setting by hand, escape the commas for gcloud:
  `gcloud run jobs update pipe17-parcel-tracking --region europe-west1 --update-env-vars='^;^PARCEL_CARRIERS=ups,usps'`.
  The next push redeploys with `--set-env-vars` and drops it, so prefer changing the default
  in `config.py`.

### Scheduler (every 30 min)

Created 2026-12-17 (it had never existed, so the job did not run on its own before then).
The other schedules use the `pipe17-sync-invoker` service account:

```bash
INVOKER_SA=pipe17-sync-invoker@pipe17-b2bops.iam.gserviceaccount.com

gcloud run jobs add-iam-policy-binding pipe17-parcel-tracking \
  --project pipe17-b2bops --region europe-west1 \
  --member="serviceAccount:$INVOKER_SA" --role=roles/run.invoker

gcloud scheduler jobs create http pipe17-parcel-tracking-schedule \
  --project pipe17-b2bops --location europe-west1 \
  --schedule="*/30 * * * *" --time-zone="Etc/UTC" \
  --uri="https://europe-west1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/5442231412/jobs/pipe17-parcel-tracking:run" \
  --http-method=POST \
  --oauth-service-account-email="$INVOKER_SA" \
  --oauth-token-scope="https://www.googleapis.com/auth/cloud-platform"
```

Verify: `gcloud run jobs executions list --job pipe17-parcel-tracking --region europe-west1
--limit 3` should show `RUN BY: pipe17-sync-invoker@...`.

## Retiring the HubSpot Operations Pipeline (replaces two zaps)

Two Track A steps replace the Zapier zaps that depended on the Operations Pipeline. Both
run inside `pipe17-airtable-sync` (every run) and `pipe17-airtable-sync-reconcile` (daily,
14-day window), switched on by `SYNC_HS_DEALS_TABLE=true` and `SYNC_OPS_STATUS=true` in
`deploy-cloud-run.yml`.

**1. Committed deals → Airtable "Hubspot Deals"** (`hubspot_deals_table.py`, replaces
"Sync HubSpot Deals with Airtable Records"). Every order Track A writes to Airtable Orders
is a deal committed to Pipe17. The deal gets one row in Hubspot Deals (`tblGygaYG3Quyf9QV`)
with the zap's fields, linked to its Orders row. The table is checked by Hubspot Deal ID
first, so the duplicate rows the zap made stop. An existing row is never rewritten; only
a missing Orders link is filled. The deal link now uses the portal id (the zap put a
contact id there).

**2. Airtable order Status → deal `operations_status`** (`ops_status_sync.py`, replaces
"Catch Airtable Order Updates and Push to Hubspot" and the Airtable automation
"Sync Order Status Update to Hubspot" that fed it). Each run reads Orders whose Status
changed in the last `OPS_STATUS_LOOKBACK_MINUTES` (the Orders "Last Modified" field watches
Status), and PATCHes only what differs on the deal: `operations_status`, plus
`delivery_date`, the friendly scheduled date and the LateShipment link when Airtable has
them. Same exclusions as the old automation: `#77` / `#99` orders and
DUPLICATE / Replacement / MISSING / DAMAGE-TRANSIT / CS-CANCEL tags. The deal stage is
never touched. Deal id comes from the Hubspot Deals lookup, then the Hubspot Deal Link,
then the `#BE` / `#CEN` order number.

**Deals with several orders** (splits like `#BE15501 - Small Filing Cabinets`, follow-ons like
`CEN1687.1`): every run reads all of the deal's orders, not just the one that changed, and the
deal shows the least-finished status among them (order in `OPS_STATUS_PROGRESS`). A deal reads
`Completed` only when every order is. Cancelled orders don't hold a deal open; a deal shows
`Order Canceled` only when all its orders are cancelled. `_REPL` / `_S` orders are separate deals.

Statuses are written as-is when they match an `operations_status` option. These Airtable
statuses have no HubSpot option yet, so they leave the deal unchanged and are logged:
`Order Partially Out of Stock`, `Order Scheduling Email Sent`, `Order Partially Scheduled`,
`Delivery Date Rejected` (also used when Delivery Date Approved = Rejected),
`Delivered with Open Items`, `QA`, `Order Partially Cancelled`. Add the option in HubSpot
with the same label and it syncs on the next run, no deploy needed. `Canceled` maps to
`Order Canceled` (`OPS_STATUS_ALIASES` holds other aliases).

### Go-live

1. Merge to `main` (auto-deploys Track A + reconcile with both flags on).
2. Turn **off** in Zapier: "Sync HubSpot Deals with Airtable Records" and
   "Catch Airtable Order Updates and Push to Hubspot". Turn **off** the Airtable automation
   "Sync Order Status Update to Hubspot" (it only posts to the Zapier hook). Leave
   "Hubspot > Airtable Order Connector" on; it links new Hubspot Deals rows to orders and
   is harmless alongside the sync's own link.
3. Backfill `operations_status` for open orders (dry run first; the window is minutes of
   Status changes, 129600 = 90 days). **Actions → Run Cloud Run Job →
   `pipe17-airtable-sync`**, args:
   `main.py,--backfill-ops-status,--lookback-min,129600,--dry-run` and check the logged
   would-updates, then run it again without `,--dry-run`.
4. Repoint any HubSpot views, reports, workflows or emails that key on Operations Pipeline
   stages to `operations_status`, then archive the pipeline.

The HubSpot token needs read access to deals, contacts, companies and owners, and write
access to deals (all already used by Track A / B except companies + owners; a missing scope
only blanks the Company or Sales Contact cell).

## The catalog-scoped Pipe17 key (`pipe17-catalog-key`)

The B2B **order-channel** keys (`pipe17-api-key-us` / `-ca`) are only authorized for
order ingestion — they return **403** on `/products`, `/inventory`, AND `/locations`.
So both of these read with the broader catalog-scoped key `pipe17-catalog-key`:

- **Track B** — translates each HubSpot base SKU to the Pipe17 product SKU by reading
  `/products`, via `PIPE17_CATALOG_API_KEY`. Until the key is wired the resolver
  **fails open** (logs a warning, sends the base SKU as-is), so orders still create;
  versioned items just aren't auto-translated.
- **Inventory** — reads `/inventory` + `/locations`, via `PIPE17_INVENTORY_READ_KEY`.

Both are wired in `deploy-cloud-run.yml` (`PIPE17_CATALOG_API_KEY=pipe17-catalog-key`
on Track B, `PIPE17_INVENTORY_READ_KEY=pipe17-catalog-key` on the inventory job).

**Grant secret access to BOTH service accounts** (the deploy fails otherwise). Cloud
Run jobs run as the default compute SA, which reads the secret at runtime, so it needs
access too — not just the deployer SA:

```bash
PROJECT_ID=pipe17-b2bops
PROJECT_NUM=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
for SA in gh-deployer@$PROJECT_ID.iam.gserviceaccount.com \
          $PROJECT_NUM-compute@developer.gserviceaccount.com; do
  gcloud secrets add-iam-policy-binding pipe17-catalog-key --project "$PROJECT_ID" \
    --member "serviceAccount:$SA" --role roles/secretmanager.secretAccessor
done
```

## Verifying / troubleshooting

- Watch the run under the repo's **Actions** tab; the deploy step streams the same
  `gcloud run jobs deploy` output you'd see in Cloud Shell.
- `PERMISSION_DENIED` on deploy → a role in step 2 is missing on the deployer SA.
- `Permission denied on secret` → step 3 didn't cover that secret name.
- Auth step fails with an OIDC/subject error → the `attribute-condition` repo string
  in step 4 must exactly match `owner/repo` (case-sensitive).
- Reading job logs afterwards is unchanged (handoff §7):
  `gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="<job>"' --project pipe17-b2bops --limit 40 --freshness=15m --format='value(timestamp,textPayload)' --order=desc`


### Status audit (weekly, read-only)

`pipe17-status-audit` runs `status_audit.py`: it compares every active Airtable Shipments
row with its Pipe17 shipping request by stage (pending / warehouse / shipped /
cancelled), posts a summary to the alerts Slack webhook, and logs the full CSV
(`AUDIT_CSV` lines). It writes nothing. The deploy workflow builds the job on every
push; the weekly schedule is a one-time Cloud Scheduler entry (Mondays 08:17 New York):

```bash
PROJECT_ID=pipe17-b2bops
REGION=europe-west1
PROJECT_NUM=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
INVOKER_SA=$(gcloud scheduler jobs describe pipe17-airtable-sync-schedule \
  --location "$REGION" --project "$PROJECT_ID" \
  --format='value(httpTarget.oidcToken.serviceAccountEmail)')

gcloud run jobs add-iam-policy-binding pipe17-status-audit \
  --project "$PROJECT_ID" --region "$REGION" \
  --member="serviceAccount:$INVOKER_SA" --role="roles/run.invoker"

gcloud scheduler jobs create http pipe17-status-audit-weekly \
  --project "$PROJECT_ID" --location "$REGION" \
  --schedule="17 8 * * 1" --time-zone="America/New_York" \
  --uri="https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_NUM/jobs/pipe17-status-audit:run" \
  --http-method=POST \
  --oauth-service-account-email="$INVOKER_SA" \
  --oauth-token-scope="https://www.googleapis.com/auth/cloud-platform"
```

Run it on demand from GitHub: Actions, "Run Cloud Run Job", job `pipe17-status-audit`,
`log_lines` 3000.

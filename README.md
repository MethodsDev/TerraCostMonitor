# Terra Cost Monitor

A lightweight, local web dashboard for monitoring spending in your [Terra](https://app.terra.bio) billing projects.
It shows daily cost trends, per-workspace and per-category breakdowns, and cloud environments or persistent disks that may be costing money while idle.

- **No installation beyond Python and the `gcloud` CLI.** The server uses only the Python standard library.
- **Your credentials stay on your machine.** The server listens only on `127.0.0.1` and calls Terra's APIs with your own Google login. It contains no keys, tokens or service accounts.
- **Works for any Terra billing project you have access to.** Switch between projects from a dropdown in the page.

---

## Features

| Panel | What it shows |
|---|---|
| **Summary tiles** | An **all-in total (est.)**: Terra's reported cost plus an estimate for standalone Google Cloud projects (see below), with % change against the previous period of the same length. Terra gross and net cost after credits, the standalone estimate split into VMs, disks, snapshots and buckets, average per day, and a recent run-rate (last 7 complete days, projected per month). Also Terra's Compute, Storage and Other totals. |
| **Daily spend** | Stacked daily bars by category, with the standalone-project estimate as a hatched segment on top. The most recent ~2 days are drawn faded because the billing export lags and those days are incomplete. Click a workspace to show only that workspace's daily spend. |
| **Top workspaces** | The 10 most expensive workspaces in the period, split by category. Click a bar to drill in. |
| **Workspace table** | Sortable and searchable, with cost per category, share of total, a daily-trend sparkline, creator, last-modified date and a link to the workspace in Terra. Can include $0 (idle) workspaces. Exportable to CSV. |
| **Running jobs & VMs** | Live view, per workspace, of active workflow submissions (with queued/running/failed workflow counts, submitter, method config and a link to the job history) and the Compute Engine VMs currently running in each workspace's Google project: vCPUs, memory, GPUs, spot/on-demand and the WDL task each Batch worker VM is running. Includes a **rough** $/hr burn estimate from approximate list prices, and flags workflow VMs whose submission is no longer active. Refreshes on demand or every 60 s. |
| **Cloud environments, GCE VMs & disks** | Jupyter/RStudio runtimes, apps and persistent disks in the project's workspaces, with status, machine type, age, last access and estimated monthly disk storage cost. Also every Compute Engine VM (running, suspended or stopped) and unattached disk in standalone Google Cloud projects, such as VMs you created yourself outside Terra, with machine shape, GPUs, attached disk size, a rough $/hr while running and the monthly storage cost of their disks. |

Date presets: 7d, 30d, this month (1st of the month through yesterday; the default), last month, 90d, 6 months and 1 year, or any custom range.

---

## Requirements

1. **Python 3.8+.** Nothing else to `pip install`.
2. **[Google Cloud SDK (`gcloud`)](https://cloud.google.com/sdk/docs/install)**, logged in with the Google account you use for Terra:
   ```bash
   gcloud auth login
   ```
   The server runs `gcloud auth print-access-token` to call Terra's APIs as you.
3. **Terra access.** To see spend data, you must be an **Owner** of the Terra billing project. Terra only returns spend reports to billing-project owners. Users can still see the workspace and runtime panels for projects they belong to. The running-jobs panel lists submissions in workspaces you can read, and VMs in workspace projects where your account can list Compute Engine instances (billing-project owners can).
4. A web browser with internet access. The page loads [Chart.js](https://www.chartjs.org/) from cdnjs.

## Install & run

```bash
git clone https://github.com/MethodsDev/TerraCostMonitor.git
cd TerraCostMonitor
python3 server.py
```

Then open **http://127.0.0.1:8765**. Press `Ctrl-C` to stop the server.

### Options

```text
python3 server.py [--billing-project NAME] [--gcp-project PROJECT ...] [--port PORT] [--host HOST]

  --billing-project  Billing project selected on load
                     (default: $TERRA_BILLING_PROJECT, else the first project you own)
  --gcp-project      Extra standalone Google Cloud project whose VMs and disks to show
                     (repeatable; default: $TERRA_GCP_PROJECTS, comma-separated). A project
                     with the same name as the selected billing project is always included
                     if it exists and you can list its VMs.
  --port             Port to listen on (default 8765)
  --host             Bind address (default 127.0.0.1)
```

You can also bookmark a specific project with `http://127.0.0.1:8765/?project=<billing-project-name>`.

> **Security note:** don't bind to `0.0.0.0` or otherwise expose the server on a network. Anyone who can reach it would be able to query Terra **with your credentials**.

### Environment variables (optional)

| Variable | Default | Purpose |
|---|---|---|
| `TERRA_BILLING_PROJECT` | *(none)* | Default billing project |
| `TERRA_GCP_PROJECTS` | *(none)* | Comma-separated standalone Google Cloud projects whose VMs and disks to show |
| `RAWLS_URL` | `https://rawls.dsde-prod.broadinstitute.org` | Terra workspace/billing API |
| `LEONARDO_URL` | `https://leonardo.dsde-prod.broadinstitute.org` | Terra cloud-environment API |
| `TERRA_UI_URL` | `https://app.terra.bio` | Base URL for workspace links |

The defaults point at production Terra, so most people never need to set these.

### What the totals include

Terra's spend report covers only the Google projects behind Terra workspaces. A billing account often also pays for
standalone Google Cloud projects (VMs, disks and buckets created outside Terra), which a Google Cloud budget alert
counts but Terra does not. The dashboard estimates those from the standalone projects shown in the bottom panel:

- **VMs:** hours run per day from Cloud Monitoring (`compute.googleapis.com/instance/uptime`, deleted VMs included),
  priced by machine type.
- **Buckets:** bytes stored per day and storage class from Cloud Monitoring (`storage.googleapis.com/storage/total_bytes`).
- **Persistent disks and snapshots:** the current ones, counted from their creation date.

Prices are approximate us-central1 list prices, kept in one table each in `static/index.html`. Not included: network
egress, storage operations and retrieval, other services, and disks or snapshots deleted during the period. Treat the
estimate as a guide; the Cloud Console's billing reports have the exact figures. Cloud Monitoring calls are billed to the
standalone project's own API quota, so that project needs the Cloud Monitoring API enabled.

### Verify your setup

```bash
python3 tests/smoke_test.py            # uses your default project
python3 tests/smoke_test.py my-project # or a specific one
```

The smoke test checks that `gcloud` is authenticated, lists your billing projects, and confirms that the dashboard's daily totals and per-workspace totals reconcile with Terra's reported total for the last 30 days.

---

## How it works

```
browser  ──►  server.py (127.0.0.1)  ──►  Terra Rawls API      (spend report, workspaces, billing projects)
                    │                └─►  Terra Leonardo API   (runtimes, apps, persistent disks)
                    └── gcloud auth print-access-token  (your identity)
```

| Data | Endpoint |
|---|---|
| Billing projects | Rawls `GET /api/billing/v2` |
| Spend | Rawls `GET /api/billing/v2/{project}/spendReport` |
| Workspaces | Rawls `GET /api/workspaces` |
| Runtimes / apps / disks | Leonardo `GET /api/google/v1/{runtimes,apps,disks}` |

- **Spend data** comes from Terra's spend report. Terra builds it from the Google Cloud **BigQuery billing export** that it configures for each billing project. Costs are shown **before credits**, with credits reported separately.
- **The 90-day limit:** Terra rejects spend-report requests longer than 90 days. The server splits longer ranges into 90-day chunks, fetches them in parallel and merges them.
- **Caching:** responses are cached in memory for 15 minutes. **↻ Refresh** bypasses the cache.
- **Server endpoints** (all JSON, all take `?project=NAME` except `/api/config`):
  - `/api/config`
  - `/api/spend?start=YYYY-MM-DD&end=YYYY-MM-DD`
  - `/api/workspaces`
  - `/api/resources`
  - Add `&refresh=1` to bypass the cache.

## Caveats

- **Billing lag.** Google billing data typically arrives 1–2 days late, so the latest days look low until they fill in.
- **Runtime/disk visibility.** Terra only returns cloud environments and disks that *your account* can see. Other users' private runtimes may not appear even if you own the billing project.
- **Estimated disk cost.** It uses approximate list prices: pd-standard $0.04, pd-balanced $0.10 and pd-ssd $0.17 per GB-month. It's a guide, not a bill.
- **Deleted workspaces** still appear in spend for the period they were active. They are marked *(deleted?)* because they no longer match a live workspace.
- **GCP only.** Azure-backed Terra billing projects haven't been tested.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `gcloud: command not found` or the server exits on startup | Install the Google Cloud SDK and run `gcloud auth login`. |
| `HTTP 401` | Your token expired or belongs to the wrong account. Run `gcloud auth login`, or check `gcloud config get account`. |
| `HTTP 403` on spend | You're not an Owner of that billing project. Ask a project owner to add you. |
| `unknown or inaccessible billing project` | The name doesn't match a project your account belongs to. Pick it from the dropdown instead. |
| Port already in use | `python3 server.py --port 8899`, or stop the old server with `lsof -ti:8765 \| xargs kill`. |
| Charts are empty or unstyled | The browser couldn't load Chart.js from `cdnjs.cloudflare.com`. Check network or proxy settings. |

## Project layout

```
server.py            # stdlib HTTP server + Terra API proxy/normalizer
static/index.html    # the single-page dashboard (vanilla JS + Chart.js)
tests/smoke_test.py  # end-to-end check against your own Terra account
```

## Contributing

Issues and pull requests are welcome. Keep the server dependency-free (Python standard library only) and the frontend in a single static file.

## License

[MIT](LICENSE)

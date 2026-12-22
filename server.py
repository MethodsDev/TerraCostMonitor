#!/usr/bin/env python3
"""Terra cost monitor - local dashboard server (stdlib only).

Proxies Terra's Rawls spend-report and submissions APIs, Leonardo (runtimes/disks)
and Compute Engine (VMs in workspace projects and standalone GCP projects) using
your gcloud credentials, normalizes the responses, and serves the dashboard UI.

    python3 server.py [--billing-project NAME] [--port 8765]

Then open http://127.0.0.1:8765 . The billing project can also be switched in the UI.
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

RAWLS = os.environ.get("RAWLS_URL", "https://rawls.dsde-prod.broadinstitute.org").rstrip("/")
LEO = os.environ.get("LEONARDO_URL", "https://leonardo.dsde-prod.broadinstitute.org").rstrip("/")
TERRA_UI = os.environ.get("TERRA_UI_URL", "https://app.terra.bio").rstrip("/")
MAX_DAYS = 90          # Rawls rejects spend-report ranges longer than 90 days
CACHE_TTL = 15 * 60    # seconds
ACTIVITY_TTL = 60      # seconds - running jobs / VMs change quickly
COMPUTE = "https://compute.googleapis.com/compute/v1"
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

ARGS = None
_token = {"value": None, "ts": 0.0}
_token_lock = threading.Lock()
_cache = {}
_cache_lock = threading.Lock()


# ---------------------------------------------------------------- auth / http
def get_token(force=False):
    with _token_lock:
        if force or not _token["value"] or time.time() - _token["ts"] > 45 * 60:
            out = subprocess.run(["gcloud", "auth", "print-access-token"],
                                 capture_output=True, text=True, check=True)
            _token["value"] = out.stdout.strip()
            _token["ts"] = time.time()
        return _token["value"]


def api_get(url, quota_project=None):
    """GET JSON as the gcloud user. quota_project bills the API quota to that project
    instead of gcloud's shared default client project (which is often rate-limited)."""
    for attempt in (0, 1):
        headers = {"Authorization": "Bearer " + get_token(force=attempt == 1),
                   "Accept": "application/json"}
        if quota_project:
            headers["x-goog-user-project"] = quota_project
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                continue
            body = e.read().decode(errors="replace")[:500]
            raise RuntimeError(f"HTTP {e.code} from {url.split('?')[0]}: {body}")


def cached(key, fn, refresh=False, ttl=CACHE_TTL):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not refresh and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (time.time(), val)
    return val


# ---------------------------------------------------------------- spend
def _chunks(start, end):
    cur = start
    while cur <= end:
        stop = min(cur + dt.timedelta(days=MAX_DAYS - 1), end)
        yield cur, stop
        cur = stop + dt.timedelta(days=1)


def _fetch_chunk(bp, s, e):
    q = urllib.parse.urlencode([("startDate", s.isoformat()), ("endDate", e.isoformat()),
                                ("aggregationKey", "Daily~Category"),
                                ("aggregationKey", "Workspace~Category"),
                                ("aggregationKey", "Workspace~Daily")])
    return api_get(f"{RAWLS}/api/billing/v2/{urllib.parse.quote(bp)}/spendReport?{q}")


def fetch_spend(bp, start, end):
    """Return normalized spend: totals, per-day by category, per-workspace, plus raw daily
    usage of standalone (non-Terra) Google Cloud projects for cost estimation."""
    with ThreadPoolExecutor(max_workers=5) as ex:
        fs = ex.submit(fetch_standalone_usage, bp, start, end)
        parts = list(ex.map(lambda c: _fetch_chunk(bp, *c), list(_chunks(start, end))))
        standalone = fs.result()

    f = float
    total = {"cost": 0.0, "credits": 0.0}
    daily = {}       # date -> {"cats": {cat: cost}, "cost": x, "credits": y}
    ws = {}          # googleProjectId -> {...}
    categories = set()

    for p in parts:
        total["cost"] += f(p["spendSummary"]["cost"])
        total["credits"] += f(p["spendSummary"]["credits"])
        for agg in p["spendDetails"]:
            key = agg["aggregationKey"]
            for row in agg["spendData"]:
                if key == "Daily":
                    # NB: use startTime as the day; endTime is meaningless here.
                    d = row["startTime"][:10]
                    rec = daily.setdefault(d, {"cats": {}, "cost": 0.0, "credits": 0.0})
                    rec["cost"] += f(row["cost"])
                    rec["credits"] += f(row["credits"])
                    for c in row.get("subAggregation", {}).get("spendData", []):
                        categories.add(c["category"])
                        rec["cats"][c["category"]] = rec["cats"].get(c["category"], 0.0) + f(c["cost"])
                elif key == "Workspace":
                    pid = row.get("googleProjectId") or row["workspace"]["name"]
                    w = ws.setdefault(pid, {"googleProject": pid,
                                            "name": row.get("workspace", {}).get("name", pid),
                                            "cost": 0.0, "credits": 0.0,
                                            "cats": {}, "daily": {}})
                    sub = row.get("subAggregation", {})
                    if sub.get("aggregationKey") == "Category":
                        # only count totals once (from the ~Category aggregation)
                        w["cost"] += f(row["cost"])
                        w["credits"] += f(row["credits"])
                        for c in sub["spendData"]:
                            categories.add(c["category"])
                            w["cats"][c["category"]] = w["cats"].get(c["category"], 0.0) + f(c["cost"])
                    elif sub.get("aggregationKey") == "Daily":
                        for d in sub["spendData"]:
                            day = d["startTime"][:10]
                            w["daily"][day] = w["daily"].get(day, 0.0) + f(d["cost"])

    # zero-fill and sort days
    days = []
    cur = start
    while cur <= end:
        k = cur.isoformat()
        rec = daily.get(k, {"cats": {}, "cost": 0.0, "credits": 0.0})
        days.append({"date": k, **rec})
        cur += dt.timedelta(days=1)

    return {"billingProject": bp, "start": start.isoformat(), "end": end.isoformat(),
            "total": total, "categories": sorted(categories), "daily": days,
            "workspaces": sorted(ws.values(), key=lambda w: -w["cost"]),
            "standalone": standalone,
            "fetchedAt": dt.datetime.now(dt.timezone.utc).isoformat()}


def fetch_billing_projects():
    rows = api_get(f"{RAWLS}/api/billing/v2")
    return sorted(({"name": r["projectName"], "roles": r.get("roles", []),
                    "cloudPlatform": r.get("cloudPlatform"), "status": r.get("status")}
                   for r in rows), key=lambda r: r["name"].lower())


# ---------------------------------------------------------------- workspaces / leo
def fetch_workspaces(bp):
    fields = ",".join(["workspace.name", "workspace.namespace", "workspace.googleProject",
                       "workspace.createdBy", "workspace.createdDate",
                       "workspace.lastModified", "workspace.bucketName", "accessLevel"])
    rows = api_get(f"{RAWLS}/api/workspaces?fields={fields}")
    return [dict(r["workspace"], accessLevel=r.get("accessLevel"))
            for r in rows if r["workspace"].get("namespace") == bp]


def fetch_resources(bp):
    projects = {w["googleProject"]: w["name"] for w in
                cached(("ws", bp), lambda: fetch_workspaces(bp))}
    runtimes = api_get(f"{LEO}/api/google/v1/runtimes")
    disks = api_get(f"{LEO}/api/google/v1/disks")
    apps = api_get(f"{LEO}/api/google/v1/apps")

    def proj(x):
        return x.get("googleProject") or x.get("cloudContext", {}).get("cloudResource")

    out_rt = []
    for r in runtimes:
        p = proj(r)
        if p not in projects:
            continue
        cfg = r.get("runtimeConfig", {}) or {}
        a = r.get("auditInfo", {}) or {}
        out_rt.append({"name": r.get("runtimeName"), "status": r.get("status"),
                       "googleProject": p, "workspace": projects[p],
                       "machineType": cfg.get("machineType") or cfg.get("masterMachineType"),
                       "cloudService": cfg.get("cloudService"),
                       "gpu": (cfg.get("gpuConfig") or {}).get("gpuType"),
                       "creator": a.get("creator"), "created": a.get("createdDate"),
                       "accessed": a.get("dateAccessed")})
    out_disk = []
    for d in disks:
        p = proj(d)
        if p not in projects:
            continue
        a = d.get("auditInfo", {}) or {}
        out_disk.append({"name": d.get("name"), "status": d.get("status"),
                         "googleProject": p, "workspace": projects[p],
                         "sizeGb": d.get("size"), "diskType": d.get("diskType"),
                         "creator": a.get("creator"), "created": a.get("createdDate"),
                         "accessed": a.get("dateAccessed")})
    out_apps = []
    for x in apps:
        p = proj(x)
        if p not in projects:
            continue
        a = x.get("auditInfo", {}) or {}
        out_apps.append({"name": x.get("appName"), "status": x.get("status"),
                         "appType": x.get("appType"), "googleProject": p,
                         "workspace": projects[p], "creator": a.get("creator"),
                         "created": a.get("createdDate"), "accessed": a.get("dateAccessed")})
    return {"runtimes": out_rt, "disks": out_disk, "apps": out_apps,
            "fetchedAt": dt.datetime.now(dt.timezone.utc).isoformat()}


# ---------------------------------------------------------------- running jobs / VMs
ACTIVE_SUBMISSION = {"Accepted", "Evaluating", "Submitting", "Submitted", "Aborting"}


def _active_submissions(bp, w):
    url = f"{RAWLS}/api/workspaces/{urllib.parse.quote(bp)}/{urllib.parse.quote(w['name'])}/submissions"
    out = []
    for s in api_get(url):
        if s.get("status") not in ACTIVE_SUBMISSION:
            continue
        ent = s.get("submissionEntity") or {}
        out.append({"submissionId": s.get("submissionId"), "status": s.get("status"),
                    "workflowStatuses": s.get("workflowStatuses") or {},
                    "submitter": s.get("submitter"), "submitted": s.get("submissionDate"),
                    "method": "/".join(filter(None, [s.get("methodConfigurationNamespace"),
                                                     s.get("methodConfigurationName")])),
                    "entity": " ".join(filter(None, [ent.get("entityType"), ent.get("entityName")])),
                    "comment": s.get("userComment") or "",
                    "workspace": w["name"], "googleProject": w["googleProject"]})
    return out


def _machine_shape(mt):
    """Best-effort (vCPUs, memory GB) from a GCE machine-type name; (None, None) if unknown."""
    parts = mt.split("-")
    if "custom" in parts:                       # [family-]custom-CPUS-MEMMB[-ext]
        i = parts.index("custom")
        try:
            return int(parts[i + 1]), int(parts[i + 2]) / 1024
        except (IndexError, ValueError):
            return None, None
    shared = {"e2-micro": (2, 1), "e2-small": (2, 2), "e2-medium": (2, 4),
              "f1-micro": (1, 0.6), "g1-small": (1, 1.7)}
    if mt in shared:
        return shared[mt]
    if len(parts) == 3 and parts[2].isdigit():
        fam, cls, n = parts[0], parts[1], int(parts[2])
        per = {"standard": 3.75 if fam == "n1" else 4, "highmem": 6.5 if fam == "n1" else 8,
               "highcpu": 0.9 if fam == "n1" else 1}.get(cls)
        if per:
            return n, n * per
    return None, None


_mt_cache = {}


def _machine_info(project, zone, mt):
    """(vCPUs, memory GB, [built-in GPUs]) for a machine type: exact from the API, else parsed."""
    if mt not in _mt_cache:
        try:
            r = api_get(f"{COMPUTE}/projects/{project}/zones/{zone}/machineTypes/{mt}")
            _mt_cache[mt] = (r.get("guestCpus"), r.get("memoryMb", 0) / 1024,
                             [{"type": a.get("guestAcceleratorType"), "count": a.get("guestAcceleratorCount", 1)}
                              for a in r.get("accelerators") or []])
        except Exception:
            return (*_machine_shape(mt), [])  # don't cache failures
    return _mt_cache[mt]


def _vm_kind(labels):
    if labels.get("leonardo") == "true":
        return "Cloud environment"
    if "goog-batch-worker" in labels or "cromwell-workflow-id" in labels or "terra-submission-id" in labels:
        return "Workflow task"
    if any(k.startswith("goog-gke") for k in labels):
        return "App (GKE node)"
    return "Other"


def _aggregated(project, kind):
    """All items of an aggregated Compute Engine list (instances, disks) across zones."""
    url, out, tok = f"{COMPUTE}/projects/{project}/aggregated/{kind}", [], None
    while True:
        q = {"returnPartialSuccess": "true", "maxResults": "500"}
        if tok:
            q["pageToken"] = tok
        r = api_get(url + "?" + urllib.parse.urlencode(q))
        for scope in (r.get("items") or {}).values():
            out.extend(scope.get(kind, []))
        tok = r.get("nextPageToken")
        if not tok:
            return out


def _vm_record(i, project, workspace):
    lab = i.get("labels") or {}
    zone = i.get("zone", "").split("/")[-1]
    mt = i.get("machineType", "").split("/")[-1]
    cpus, mem, builtin_gpus = _machine_info(project, zone, mt)
    sch = i.get("scheduling") or {}
    sub = lab.get("terra-submission-id", "")
    gpus = [{"type": g.get("acceleratorType", "").split("/")[-1], "count": g.get("acceleratorCount", 1)}
            for g in i.get("guestAccelerators") or []] or builtin_gpus
    return {
        "id": i.get("id"), "name": i.get("name"), "status": i.get("status"), "zone": zone, "machineType": mt,
        "vcpus": cpus, "memGb": mem, "gpus": gpus,
        "preemptible": bool(sch.get("preemptible")) or sch.get("provisioningModel") == "SPOT",
        "kind": _vm_kind(lab),
        "submissionId": sub[len("terra-"):] if sub.startswith("terra-") else (sub or None),
        "workflowId": (lab.get("cromwell-workflow-id") or "").replace("cromwell-", "", 1) or None,
        "task": lab.get("wdl-task-name"),
        "subworkflow": lab.get("cromwell-sub-workflow-name"),
        "created": i.get("creationTimestamp"),
        "started": i.get("lastStartTimestamp") or i.get("creationTimestamp"),
        "stopped": i.get("lastStopTimestamp") or i.get("lastSuspendedTimestamp"),
        "localSsdGb": sum(int(d.get("diskSizeGb") or 0) for d in i.get("disks") or []
                          if d.get("type") == "SCRATCH"),
        "workspace": workspace, "googleProject": project}


def _instances(w):
    """All Compute Engine instances in a workspace's Google project (all zones)."""
    return [_vm_record(i, w["googleProject"], w["name"])
            for i in _aggregated(w["googleProject"], "instances")]


def fetch_activity(bp):
    """Active workflow submissions and Compute Engine VMs across the project's workspaces."""
    ws = cached(("ws", bp), lambda: fetch_workspaces(bp))
    visible = [w for w in ws if w.get("accessLevel") != "NO ACCESS"]
    errors = []

    def safe(fn, w, what):
        try:
            return fn(w)
        except Exception as e:  # one bad workspace/project must not sink the whole view
            errors.append({"workspace": w["name"], "what": what, "error": str(e)[:300]})
            return []

    with ThreadPoolExecutor(max_workers=16) as ex:
        subs_f = [ex.submit(safe, lambda w: _active_submissions(bp, w), w, "submissions") for w in visible]
        vms_f = [ex.submit(safe, _instances, w, "vms") for w in ws]
        subs = [s for f in subs_f for s in f.result()]
        vms = [v for f in vms_f for v in f.result()]

    return {"submissions": sorted(subs, key=lambda s: s["submitted"] or ""),
            "vms": vms, "errors": errors,
            "workspacesScanned": len(ws), "submissionsHidden": len(ws) - len(visible),
            # workspaces whose submissions we could not list (no access or lookup error):
            # their VMs cannot be matched to submissions, so must not be called orphans
            "submissionsUnknown": sorted({w["name"] for w in ws if w not in visible} |
                                         {e["workspace"] for e in errors if e["what"] == "submissions"}),
            "fetchedAt": dt.datetime.now(dt.timezone.utc).isoformat()}


# ---------------------------------------------------------------- standalone GCE projects
def _gce_project(project):
    """VMs and disks in one ordinary (non-workspace) Google Cloud project."""
    with ThreadPoolExecutor(max_workers=2) as ex:
        fi = ex.submit(_aggregated, project, "instances")
        fd = ex.submit(_aggregated, project, "disks")
        instances, disks = fi.result(), fd.result()
    vms = [_vm_record(i, project, None) for i in instances]
    out_disks = [{"name": d.get("name"), "zone": d.get("zone", "").split("/")[-1],
                  "sizeGb": int(d.get("sizeGb") or 0), "diskType": d.get("type", "").split("/")[-1],
                  "status": d.get("status"),
                  "users": [u.split("/")[-1] for u in d.get("users") or []],
                  "created": d.get("creationTimestamp"),
                  "lastAttach": d.get("lastAttachTimestamp"), "lastDetach": d.get("lastDetachTimestamp"),
                  "googleProject": project} for d in disks]
    return vms, out_disks


def fetch_gce(bp):
    """VMs and disks in standalone Google Cloud projects: the one named like the billing
    project (if it exists and you can list it) plus any given with --gcp-project."""
    extra = list(dict.fromkeys(ARGS.gcp_project or []))
    projects = list(dict.fromkeys([bp] + extra))
    vms, disks, errors, scanned = [], [], [], []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {p: ex.submit(_gce_project, p) for p in projects}
        for p, f in futs.items():
            try:
                v, d = f.result()
                vms += v
                disks += d
                scanned.append(p)
            except Exception as e:
                # a same-named project is only a guess: no access / no such project is not an error
                if p in extra:
                    errors.append({"project": p, "error": str(e)[:300]})
    return {"projects": scanned, "vms": vms, "disks": disks, "errors": errors,
            "fetchedAt": dt.datetime.now(dt.timezone.utc).isoformat()}


# ---------------------------------------------------------------- standalone usage history
MONITORING = "https://monitoring.googleapis.com/v3"


def _z(d):
    return dt.datetime.combine(d, dt.time(), tzinfo=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _timeseries(project, metric, start, end, aligner, group_by):
    """Daily (UTC) time series for one project, grouped by the given fields.
    Returns [(labels dict, {date: value})]."""
    q = {"filter": f'metric.type="{metric}" AND resource.labels.project_id="{project}"',
         "interval.startTime": _z(start), "interval.endTime": _z(end + dt.timedelta(days=1)),
         "aggregation.alignmentPeriod": "86400s", "aggregation.perSeriesAligner": aligner,
         "aggregation.crossSeriesReducer": "REDUCE_SUM", "aggregation.groupByFields": group_by,
         "pageSize": "1000"}
    out, tok = [], None
    while True:
        if tok:
            q["pageToken"] = tok
        r = api_get(f"{MONITORING}/projects/{project}/timeSeries?" + urllib.parse.urlencode(q, doseq=True),
                    quota_project=project)
        for t in r.get("timeSeries", []):
            lab = {**(t.get("metric", {}).get("labels") or {}), **(t.get("resource", {}).get("labels") or {}),
                   **((t.get("metadata") or {}).get("systemLabels") or {})}
            if lab.get("project_id", project) != project:   # metrics scope may include other projects
                continue
            vals = {}
            for pt in t.get("points", []):
                v = pt["value"]
                # the point ending at midnight D+1 covers day D
                day = (dt.datetime.fromisoformat(pt["interval"]["endTime"].replace("Z", "+00:00"))
                       - dt.timedelta(seconds=1)).date().isoformat()
                vals[day] = float(v.get("doubleValue", v.get("int64Value", 0)))
            out.append((lab, vals))
        tok = r.get("nextPageToken")
        if not tok:
            return out


def _snapshots(project):
    url, out, tok = f"{COMPUTE}/projects/{project}/global/snapshots", [], None
    while True:
        q = {"maxResults": "500"}
        if tok:
            q["pageToken"] = tok
        r = api_get(url + "?" + urllib.parse.urlencode(q))
        out += [{"name": x.get("name"), "storageGb": int(x.get("storageBytes") or 0) / 2**30,
                 "type": x.get("snapshotType") or "STANDARD", "created": x.get("creationTimestamp")}
                for x in r.get("items", [])]
        tok = r.get("nextPageToken")
        if not tok:
            return out


def _standalone_project_usage(project, start, end, current):
    """Daily usage for one standalone project: VM hours (incl. deleted VMs, from Cloud Monitoring),
    bucket GiB by storage class (Cloud Monitoring), plus current disks and snapshots."""
    with ThreadPoolExecutor(max_workers=3) as ex:
        fu = ex.submit(_timeseries, project, "compute.googleapis.com/instance/uptime", start, end, "ALIGN_SUM",
                       ["metric.label.instance_name", "resource.label.instance_id", "resource.label.zone",
                        "metadata.system_labels.machine_type"])
        fb = ex.submit(_timeseries, project, "storage.googleapis.com/storage/total_bytes", start, end, "ALIGN_MEAN",
                       ["resource.label.bucket_name", "metric.label.storage_class"])
        fsn = ex.submit(_snapshots, project)
        uptime, buckets, snaps = fu.result(), fb.result(), fsn.result()
    by_id = {v.get("id"): v for v in current["vms"] if v["googleProject"] == project}
    vms = []
    for lab, vals in uptime:
        mt, zone = lab.get("machine_type") or "", lab.get("zone") or ""
        cur = by_id.get(lab.get("instance_id"))
        cpus, mem, gpus = cur and (cur["vcpus"], cur["memGb"], cur["gpus"]) or _machine_info(project, zone, mt)
        vms.append({"name": lab.get("instance_name"), "zone": zone, "machineType": mt,
                    "vcpus": cpus, "memGb": mem, "gpus": gpus, "exists": bool(cur),
                    "preemptible": bool(cur and cur["preemptible"]),
                    "hours": {d: round(v / 3600, 3) for d, v in vals.items() if v}})
    gcs = [{"bucket": lab.get("bucket_name"), "storageClass": lab.get("storage_class"),
            "gib": {d: v / 2**30 for d, v in vals.items()}} for lab, vals in buckets]
    days = sorted({d for x in vms for d in x["hours"]} | {d for x in gcs for d in x["gib"]})
    return {"vms": vms, "gcs": gcs, "snapshots": snaps,
            "disks": [d for d in current["disks"] if d["googleProject"] == project],
            "firstDay": days[0] if days else None}


def fetch_standalone_usage(bp, start, end):
    """Raw daily usage of the standalone projects shown in the GCE panel (the dashboard prices it)."""
    try:
        current = cached(("gce", bp), lambda: fetch_gce(bp), ttl=ACTIVITY_TTL)
    except Exception as e:
        return {"projects": [], "error": str(e)[:300]}
    out = {"projects": current["projects"], "byProject": {}, "errors": []}
    for project in current["projects"]:
        try:
            out["byProject"][project] = _standalone_project_usage(project, start, end, current)
        except Exception as e:  # never sink the Terra spend report
            out["errors"].append({"project": project, "error": str(e)[:300]})
    return out


# ---------------------------------------------------------------- http handler
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=STATIC_DIR, **kw)

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/"):
            super().log_message(fmt, *args)

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if not u.path.startswith("/api/"):
            return super().do_GET()
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        refresh = q.get("refresh") == "1"
        try:
            projects = cached(("bps",), fetch_billing_projects)
            names = [p["name"] for p in projects]
            if u.path == "/api/config":
                default = ARGS.billing_project if ARGS.billing_project in names else \
                    next((p["name"] for p in projects if "Owner" in p["roles"]), names[0] if names else None)
                return self._json(200, {"billingProject": default, "billingProjects": projects,
                                        "terraUi": TERRA_UI,
                                        "today": dt.date.today().isoformat()})
            bp = q.get("project") or ARGS.billing_project
            if bp not in names:
                return self._json(400, {"error": f"unknown or inaccessible billing project: {bp!r}"})
            if u.path == "/api/spend":
                start = dt.date.fromisoformat(q["start"])
                end = dt.date.fromisoformat(q["end"])
                if end < start:
                    return self._json(400, {"error": "end before start"})
                if (end - start).days > 3 * 366:
                    return self._json(400, {"error": "range too long (max ~3 years)"})
                return self._json(200, cached(("spend", bp, start, end),
                                              lambda: fetch_spend(bp, start, end), refresh))
            if u.path == "/api/workspaces":
                return self._json(200, cached(("ws", bp), lambda: fetch_workspaces(bp), refresh))
            if u.path == "/api/resources":
                return self._json(200, cached(("res", bp), lambda: fetch_resources(bp), refresh))
            if u.path == "/api/gce":
                return self._json(200, cached(("gce", bp), lambda: fetch_gce(bp), refresh,
                                              ttl=ACTIVITY_TTL))
            if u.path == "/api/activity":
                return self._json(200, cached(("act", bp), lambda: fetch_activity(bp), refresh,
                                              ttl=ACTIVITY_TTL))
            return self._json(404, {"error": "unknown endpoint"})
        except Exception as e:  # surface upstream errors to the UI
            return self._json(502, {"error": str(e)})


def main():
    global ARGS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--billing-project", default=os.environ.get("TERRA_BILLING_PROJECT"),
                    help="billing project selected on load (default: $TERRA_BILLING_PROJECT, "
                         "else the first one you own)")
    env_gcp = [p for p in os.environ.get("TERRA_GCP_PROJECTS", "").replace(",", " ").split() if p]
    ap.add_argument("--gcp-project", action="append", default=env_gcp, metavar="PROJECT",
                    help="extra standalone Google Cloud project whose VMs and disks to show "
                         "(repeatable; default: $TERRA_GCP_PROJECTS, comma-separated). A project "
                         "named like the billing project is included automatically if you can list it.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default localhost only - the server uses YOUR credentials)")
    ARGS = ap.parse_args()
    get_token()  # fail fast if gcloud isn't authenticated
    srv = ThreadingHTTPServer((ARGS.host, ARGS.port), Handler)
    print(f"Terra cost monitor -> http://{ARGS.host}:{ARGS.port}  (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

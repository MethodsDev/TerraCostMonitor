#!/usr/bin/env python3
"""End-to-end smoke test against your own Terra account.

    python3 tests/smoke_test.py [BILLING_PROJECT]

Checks gcloud auth, lists your billing projects, fetches the last 30 days of
spend through the same code the dashboard uses, and checks that daily and
per-workspace totals reconcile with Terra's reported summary.
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import server  # noqa: E402


def main():
    server.get_token()
    print("✓ gcloud access token obtained")

    projects = server.fetch_billing_projects()
    if not projects:
        sys.exit("✗ your account has no Terra billing projects")
    print(f"✓ {len(projects)} billing project(s): " +
          ", ".join(f"{p['name']}{'' if 'Owner' in p['roles'] else ' (not owner)'}" for p in projects))

    bp = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("TERRA_BILLING_PROJECT") or \
        next((p["name"] for p in projects if "Owner" in p["roles"]), projects[0]["name"])
    end = dt.date.today() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=29)
    s = server.fetch_spend(bp, start, end)
    total = s["total"]["cost"]
    daily = sum(d["cost"] for d in s["daily"])
    ws = sum(w["cost"] for w in s["workspaces"])
    print(f"✓ spend for {bp} {start}..{end}: ${total:,.2f} gross, "
          f"{len(s['workspaces'])} workspaces with spend")

    ok = abs(daily - total) < 0.05 + 0.001 * total and abs(ws - total) < 0.05 + 0.001 * total
    print(f"{'✓' if ok else '✗'} totals reconcile: summary ${total:,.2f}, "
          f"daily sum ${daily:,.2f}, workspace sum ${ws:,.2f}")

    wsl = server.fetch_workspaces(bp)
    print(f"✓ {len(wsl)} workspace(s) in {bp}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

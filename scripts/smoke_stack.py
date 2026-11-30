"""Smoke-check a running local stack (``docker compose up``).

Checks readiness, the demo key, that the worker's sourcing runs completed, and how the demo job's
applications are distributed across statuses. Optionally pushes a signed webhook through
Fake_Sources with ``--push``.

    uv run python scripts/smoke_stack.py [--push]
"""

import argparse
import json
import sys
import time
import urllib.request
from typing import Any

API = "http://127.0.0.1:8200/v1"
FAKE = "http://127.0.0.1:8300"
KEY = "hp_demo-recruiter-key-change-me"
TENANT = "00000000-0000-4000-8000-000000000001"


def call(method: str, url: str, body: dict[str, Any] | None = None, auth: bool = True) -> Any:
    request = urllib.request.Request(url, method=method)
    if auth:
        request.add_header("Authorization", f"Bearer {KEY}")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, data=data, timeout=30) as response:
        return json.loads(response.read() or b"null")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--push", action="store_true", help="push 3 Naukri profiles by webhook")
    parser.add_argument("--wait", type=float, default=20.0)
    args = parser.parse_args()

    print("ready:", call("GET", f"{API}/health/ready", auth=False))
    print("whoami:", call("GET", f"{API}/whoami"))
    if args.push:
        pushed = call(
            "POST",
            f"{FAKE}/admin/push",
            {
                "provider": "naukri",
                "target_url": f"http://api:8200/v1/tenants/{TENANT}/sources/naukri/webhooks",
                "count": 3,
                "job_ref": "NKJOB-DEMO",
            },
            auth=False,
        )
        print("push:", pushed)
    time.sleep(args.wait)
    job = call("GET", f"{API}/jobs")["items"][0]
    for query in call("GET", f"{API}/jobs/{job['id']}/sourcing-queries")["items"]:
        runs = call("GET", f"{API}/jobs/{job['id']}/sourcing-queries/{query['id']}/runs")["items"]
        print(query["provider"], [(r["status"], r["received"]) for r in runs])
    items = call("GET", f"{API}/jobs/{job['id']}/applications")["items"]
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    print("applications:", len(items), counts)
    return 0 if items else 1


if __name__ == "__main__":
    sys.exit(main())

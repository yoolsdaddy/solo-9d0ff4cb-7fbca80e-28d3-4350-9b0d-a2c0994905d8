#!/usr/bin/env python3
"""End-to-end demo against a running server (default http://localhost:8000).

Scenario: the specified backup line is A -> B -> C -> D, the ingress can
push at most 3 labels.  Initially the whole line is the unique shortest
path, so a single node segment suffices.  Re-pricing C -> D then makes the
detour via E cheaper: the registered stack may drift, and the revalidation
pinpoints the earliest risky hop and offers an alternative stack.
"""
from __future__ import annotations

import json
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"

EDGES = [
    {"source": "A", "target": "B", "cost": 1},
    {"source": "B", "target": "C", "cost": 1},
    {"source": "C", "target": "D", "cost": 1},
    {"source": "A", "target": "E", "cost": 2},
    {"source": "E", "target": "D", "cost": 2},
]
PATH = ["A", "B", "C", "D"]
LABEL_LIMIT = 3


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        BASE + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def show(title: str, payload: dict) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def main() -> None:
    topo = call("POST", "/topologies", {"name": "backup-line-demo", "edges": EDGES})
    tid = topo["id"]
    show("topology created", topo)

    planned = call(
        "POST", f"/topologies/{tid}/plans",
        {"path": PATH, "label_limit": LABEL_LIMIT},
    )
    show("plan (before re-pricing)", planned)

    reg = call(
        "POST", f"/topologies/{tid}/registrations",
        {"path": PATH, "label_limit": LABEL_LIMIT, "segments": planned["segments"]},
    )
    show("stack registered", reg)

    call(
        "POST", f"/topologies/{tid}/cost-updates",
        {"updates": [{"source": "C", "target": "D", "cost": 3}]},
    )
    print("\n>>> link C -> D re-priced from 1 to 3 (detour A-E-D is now cheaper)")

    outcome = call("POST", f"/topologies/{tid}/registrations/{reg['id']}/revalidate")
    show("revalidation after re-pricing", outcome)

    kept = call("GET", f"/topologies/{tid}/registrations/{reg['id']}")
    show("original registration kept for audit", kept)


if __name__ == "__main__":
    main()

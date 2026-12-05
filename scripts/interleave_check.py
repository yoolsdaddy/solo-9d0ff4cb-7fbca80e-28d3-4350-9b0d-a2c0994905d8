#!/usr/bin/env python3
"""Real-HTTP interleaving / atomicity verification for the SR service.

Runs against a live server (default http://localhost:8000, e.g. the
Docker Compose stack) and checks, over real network requests with worker
threads:

1. A price batch containing a non-existent link is rejected as a whole and
   leaves costs and the version untouched (atomic failure).
2. While a deterministic re-pricing schedule runs, concurrent plans and
   revalidations each report the exact topology version they used, and their
   payloads are byte-for-byte (semantically) equal to recomputing the core
   against the reconstructed graph of that version.
3. Concurrent registrations are either cleanly rejected (stack not usable at
   the version they hit) or saved with a version whose graph accepts them;
   the final registration list and audit history are consistent.

The script only relies on the Python standard library plus ``app.sr`` (which
itself is stdlib-only), so it can run on the host with plain Python 3.11::

    python3 scripts/interleave_check.py http://localhost:8000

Exit code 0 means every check passed.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.sr import (  # noqa: E402  (repo root on sys.path)
    Segment,
    Graph,
    GraphError,
    plan,
    revalidate,
    validate_stack,
)

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
PLAN_ROUNDS = int(sys.argv[2]) if len(sys.argv) > 2 else 30
REVAL_ROUNDS = int(sys.argv[3]) if len(sys.argv) > 3 else 15
REG_ROUNDS = int(sys.argv[4]) if len(sys.argv) > 4 else 15

EDGES = [
    {"source": "A", "target": "B", "cost": 1},
    {"source": "B", "target": "C", "cost": 1},
    {"source": "C", "target": "D", "cost": 1},
    {"source": "A", "target": "E", "cost": 2},
    {"source": "E", "target": "D", "cost": 2},
]
EDGE_TUPLES = [(e["source"], e["target"], e["cost"]) for e in EDGES]
PATH = ["A", "B", "C", "D"]
LIMIT = 3
# Deterministic toggle schedule for C->D; the single updater thread applies
# these sequentially, so server versions 2..N+1 correspond to these graphs.
SCHEDULE = [3, 1, 3, 1, 3, 1, 3, 1, 3, 1]

failures: list[str] = []
checks = 0


def check(condition: bool, label: str) -> None:
    global checks
    checks += 1
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}")
    if not condition:
        failures.append(label)


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(
        BASE + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def build_version_graphs() -> dict[int, Graph]:
    """Reconstruct the complete graph for every schedule version."""
    versions: dict[int, Graph] = {1: Graph()}
    for u, v, c in EDGE_TUPLES:
        versions[1].add_edge(u, v, c)
    current = versions[1]
    for i, cost in enumerate(SCHEDULE, start=2):
        nxt = current.copy()
        nxt.set_cost("C", "D", cost)
        versions[i] = nxt
        current = nxt
    return versions


def main() -> int:
    print(f"Interleaving check against {BASE}")
    versions = build_version_graphs()
    final_version = len(SCHEDULE) + 1

    status, topo = call("POST", "/topologies", {"name": "interleave-check", "edges": EDGES})
    check(status == 201, f"topology created (HTTP {status})")
    tid = topo["id"]

    status, planned = call(
        "POST", f"/topologies/{tid}/plans", {"path": PATH, "label_limit": LIMIT}
    )
    check(status == 200 and planned["label_count"] == 1, "initial plan is one node segment")
    v1_stack = planned["segments"]
    v1_segments = [Segment.from_dict(s) for s in v1_stack]

    status, reg = call(
        "POST", f"/topologies/{tid}/registrations",
        {"path": PATH, "label_limit": LIMIT, "segments": v1_stack},
    )
    check(status == 201 and reg["topology_version"] == 1, "v1 stack registered at version 1")
    rid = reg["id"]

    plan_results: list[dict] = []
    reval_results: list[dict] = []
    reg_results: list[tuple[int, dict]] = []
    update_versions: list[int] = []

    def updater() -> None:
        for cost in SCHEDULE:
            st, body = call(
                "POST", f"/topologies/{tid}/cost-updates",
                {"updates": [{"source": "C", "target": "D", "cost": cost}]},
            )
            if st == 200:
                update_versions.append(body["version"])
            else:
                failures.append(f"updater failed: HTTP {st} {body}")

    def planner() -> None:
        for _ in range(PLAN_ROUNDS):
            st, body = call(
                "POST", f"/topologies/{tid}/plans",
                {"path": PATH, "label_limit": LIMIT},
            )
            plan_results.append((st, body))

    def revalidator() -> None:
        for _ in range(REVAL_ROUNDS):
            st, body = call(
                "POST", f"/topologies/{tid}/registrations/{rid}/revalidate"
            )
            reval_results.append((st, body))

    def registrar() -> None:
        for _ in range(REG_ROUNDS):
            st, body = call(
                "POST", f"/topologies/{tid}/registrations",
                {"path": PATH, "label_limit": LIMIT, "segments": v1_stack},
            )
            reg_results.append((st, body))

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            pool.submit(updater),
            pool.submit(planner),
            pool.submit(revalidator),
            pool.submit(registrar),
        ]
        for fut in futures:
            fut.result()

    print(f"\nStorm done: {PLAN_ROUNDS} plans, {REVAL_ROUNDS} revalidations, "
          f"{REG_ROUNDS} registrations, {len(SCHEDULE)} updates")

    # -- update schedule --------------------------------------------------
    check(update_versions == list(range(2, final_version + 1)),
          f"successful updates assigned sequential versions {update_versions}")

    # -- plans: each result must equal the plan of its labelled version ----
    check(len(plan_results) == PLAN_ROUNDS, "all plan calls returned")
    for st, body in plan_results:
        if st != 200:
            check(False, f"plan HTTP {st}: {body}")
            continue
        v = body.get("topology_version")
        expected = plan(versions[v], PATH, LIMIT)
        ok = (
            v in versions
            and body["feasible"] == expected.feasible
            and body["label_count"] == expected.label_count
            and body.get("segments") == (
                [s.to_dict() for s in expected.segments] if expected.feasible else None
            )
        )
        check(ok, f"plan at version {v} matches recomputation on that complete version")

    # -- revalidations: response + audit history must use the same version -
    check(len(reval_results) == REVAL_ROUNDS, "all revalidation calls returned")
    for st, body in reval_results:
        if st != 200:
            check(False, f"revalidate HTTP {st}: {body}")
            continue
        v = body.get("topology_version")
        expected = revalidate(versions[v], PATH, v1_segments, LIMIT)
        ok = (
            v in versions
            and body["status"] == expected.status
            and body.get("deviation")
            == (expected.deviation.to_dict() if expected.deviation else None)
        )
        check(ok, f"revalidation at version {v} matches recomputation on that version")

    st, kept = call("GET", f"/topologies/{tid}/registrations/{rid}")
    history = kept.get("history", [])
    check(st == 200 and len(history) == REVAL_ROUNDS,
          f"audit history has one entry per revalidation ({len(history)}/{REVAL_ROUNDS})")
    history_ok = all(
        e.get("topology_version") in versions
        and e.get("status")
        == revalidate(
            versions[e["topology_version"]], PATH, v1_segments, LIMIT
        ).status
        for e in history
    )
    check(history_ok, "every history entry annotates a version whose graph yields its status")
    check(kept["topology_version"] == 1 and kept["segments"] == v1_stack,
          "original registration remains untouched at version 1")

    # -- registrations: count + per-record version validity ----------------
    created = [body for st, body in reg_results if st == 201]
    rejected = [body for st, body in reg_results if st == 400]
    bad_status = [st for st, _ in reg_results if st not in (201, 400)]
    check(not bad_status, f"registration calls only 201/400 (unexpected: {bad_status})")
    print(f"  registrations during storm: {len(created)} accepted, {len(rejected)} rejected")

    st, listing = call("GET", f"/topologies/{tid}/registrations")
    check(st == 200 and len(listing) == 1 + len(created),
          f"registration list count {len(listing)} == 1 initial + {len(created)} accepted")
    list_ok = True
    for reg in listing:
        v = reg["topology_version"]
        try:
            validate_stack(
                versions[v], PATH,
                [Segment.from_dict(s) for s in reg["segments"]],
                reg["label_limit"],
            )
        except GraphError:
            list_ok = False
    check(list_ok, "every stored registration is valid against its recorded version")
    created_ids = {b["id"] for b in created}
    listed_ids = {r["id"] for r in listing}
    check(created_ids <= listed_ids, "every accepted registration appears in the listing")

    # -- atomic failure after the storm -----------------------------------
    before = call("GET", f"/topologies/{tid}")[1]
    st, body = call(
        "POST", f"/topologies/{tid}/cost-updates",
        {"updates": [
            {"source": "A", "target": "B", "cost": 9},   # valid-looking first
            {"source": "MISSING", "target": "LINK", "cost": 1},  # bad link
        ]},
    )
    check(st == 400, f"mixed batch with missing link rejected (HTTP {st})")
    after = call("GET", f"/topologies/{tid}")[1]
    check(after["version"] == before["version"] == final_version,
          f"failed batch keeps version {final_version} (got {after['version']})")
    costs_after = {(e["source"], e["target"]): e["cost"] for e in after["edges"]}
    expected_costs = {(u, v): c for u, v, c in EDGE_TUPLES}
    expected_costs[("C", "D")] = SCHEDULE[-1]
    check(costs_after == expected_costs,
          "failed batch applied no partial cost change (A->B still 1, C->D final)")

    print(f"\n{checks - len(failures)}/{checks} checks passed")
    if failures:
        print("FAILURES:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("ALL INTERLEAVING CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

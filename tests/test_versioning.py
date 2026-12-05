"""Regression tests for batch atomicity and version-consistent graph use.

These tests pin down the defects described in the task:

* a cost-update batch containing a non-existent link must fail as a whole —
  earlier updates in the same batch must not take effect and the version
  must not advance;
* every plan / revalidation result must be computed from one complete
  topology version, and the version reported (and written into revalidation
  history) must be the version whose costs were used;
* a new registration is saved only when its stack applies to the current
  complete topology, and it is stamped with that very version;
* concurrent requests interleaved with re-pricing never observe a mixed
  version and never mis-label a result.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app, store
from app.sr import Segment, plan, revalidate, validate_stack

EDGES = [
    {"source": "A", "target": "B", "cost": 1},
    {"source": "B", "target": "C", "cost": 1},
    {"source": "C", "target": "D", "cost": 1},
    {"source": "A", "target": "E", "cost": 2},
    {"source": "E", "target": "D", "cost": 2},
]
EDGE_COSTS = {(e["source"], e["target"]): e["cost"] for e in EDGES}
PATH = ["A", "B", "C", "D"]
LABEL_LIMIT = 3


@pytest.fixture()
def client():
    store.reset()
    return TestClient(app)


@pytest.fixture()
def topology_id(client):
    resp = client.post("/topologies", json={"name": "versioning", "edges": EDGES})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def costs_of(client: TestClient, tid: str) -> dict[tuple[str, str], int]:
    body = client.get(f"/topologies/{tid}").json()
    assert body["version"] == store.get_topology(tid)["version"]
    return {(e["source"], e["target"]): e["cost"] for e in body["edges"]}


# ---------------------------------------------------------------------------
# Atomic cost-update batches
# ---------------------------------------------------------------------------
class TestAtomicCostUpdates:
    def test_failed_batch_middle_missing_link_leaves_everything_unchanged(
        self, client, topology_id
    ):
        before = costs_of(client, topology_id)
        assert before == EDGE_COSTS

        # The invalid link sits in the MIDDLE: a naive incremental applier
        # would already have committed A->B = 5 before hitting X->Y.
        resp = client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={
                "updates": [
                    {"source": "A", "target": "B", "cost": 5},
                    {"source": "X", "target": "Y", "cost": 1},
                    {"source": "B", "target": "C", "cost": 7},
                ]
            },
        )
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "X" in detail and "Y" in detail

        after = costs_of(client, topology_id)
        assert after == EDGE_COSTS  # no partial update survived
        topo = client.get(f"/topologies/{topology_id}").json()
        assert topo["version"] == 1  # failed batch must not bump the version

    def test_failed_batch_first_invalid_also_atomic(self, client, topology_id):
        resp = client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={
                "updates": [
                    {"source": "NO", "target": "LINK", "cost": 1},
                    {"source": "A", "target": "B", "cost": 9},
                ]
            },
        )
        assert resp.status_code == 400
        assert costs_of(client, topology_id) == EDGE_COSTS
        assert client.get(f"/topologies/{topology_id}").json()["version"] == 1

    def test_failed_batch_bad_cost_is_rejected_by_schema(self, client, topology_id):
        # cost <= 0 is a 422 at request validation: the whole request is
        # rejected before any store mutation.
        resp = client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={
                "updates": [
                    {"source": "A", "target": "B", "cost": 4},
                    {"source": "B", "target": "C", "cost": 0},
                ]
            },
        )
        assert resp.status_code == 422
        assert costs_of(client, topology_id) == EDGE_COSTS
        assert client.get(f"/topologies/{topology_id}").json()["version"] == 1

    def test_successful_batch_applies_all_and_bumps_once(self, client, topology_id):
        resp = client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={
                "updates": [
                    {"source": "A", "target": "B", "cost": 4},
                    {"source": "C", "target": "D", "cost": 3},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["version"] == 2
        assert body["applied"] == 2

        costs = costs_of(client, topology_id)
        assert costs[("A", "B")] == 4
        assert costs[("C", "D")] == 3
        assert costs[("B", "C")] == 1  # untouched edge
        assert client.get(f"/topologies/{topology_id}").json()["version"] == 2

        # The store retains exactly one snapshot per published version.
        rec = store.get_topology(topology_id)
        assert sorted(rec["graph_versions"]) == [1, 2]
        assert rec["graph_versions"][2].edge_cost("A", "B") == 4

    def test_repeated_failed_batches_do_not_advance_versions(self, client, topology_id):
        for _ in range(3):
            resp = client.post(
                f"/topologies/{topology_id}/cost-updates",
                json={
                    "updates": [
                        {"source": "C", "target": "D", "cost": 9},
                        {"source": "G", "target": "H", "cost": 2},
                    ]
                },
            )
            assert resp.status_code == 400
        # Every batch applied its first update before hitting the missing
        # link in the baseline; the fixed service must keep the old cost.
        costs = costs_of(client, topology_id)
        assert costs[("C", "D")] == 1
        assert client.get(f"/topologies/{topology_id}").json()["version"] == 1
        rec = store.get_topology(topology_id)
        assert sorted(rec["graph_versions"]) == [1]
        assert rec["graph"].edge_cost("C", "D") == 1


# ---------------------------------------------------------------------------
# Registration version stamping
# ---------------------------------------------------------------------------
class TestRegistrationVersioning:
    def _register_demo_stack(self, client: TestClient, tid: str, limit: int = LABEL_LIMIT):
        planned = client.post(
            f"/topologies/{tid}/plans", json={"path": PATH, "label_limit": limit}
        ).json()
        assert planned["topology_version"] == 1
        resp = client.post(
            f"/topologies/{tid}/registrations",
            json={
                "path": PATH,
                "label_limit": limit,
                "segments": planned["segments"],
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    def test_registration_stamped_with_validated_version(self, client, topology_id):
        reg = self._register_demo_stack(client, topology_id)
        assert reg["topology_version"] == 1
        # The recorded version's graph really accepts the registered stack.
        graph = store.version_graph(store.get_topology(topology_id), 1)
        segments = [Segment.from_dict(s) for s in reg["segments"]]
        validate_stack(graph, PATH, segments, LABEL_LIMIT)  # no raise

    def test_old_stack_cannot_be_saved_under_new_version(self, client, topology_id):
        reg = self._register_demo_stack(client, topology_id)
        rid = reg["id"]

        # Re-price C->D so the single A->D node segment is no longer usable.
        upd = client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={"updates": [{"source": "C", "target": "D", "cost": 3}]},
        )
        assert upd.json()["version"] == 2

        # The same stack payload (planned at v1) must be rejected now: the
        # endpoint validates against the current complete version and never
        # stamps an old-cost result with the new version.
        resp = client.post(
            f"/topologies/{topology_id}/registrations",
            json={
                "path": PATH,
                "label_limit": LABEL_LIMIT,
                "segments": reg["segments"],
            },
        )
        assert resp.status_code == 400
        assert "not usable" in resp.json()["detail"]

        # Only the original registration exists; the rejected one was not
        # stored.  The original is untouched and still stamped v1.
        listed = client.get(f"/topologies/{topology_id}/registrations").json()
        assert [r["id"] for r in listed] == [rid]
        kept = client.get(
            f"/topologies/{topology_id}/registrations/{rid}"
        ).json()
        assert kept["topology_version"] == 1
        assert kept["segments"] == reg["segments"]

        # Revert to v3: the stack applies again and may be registered, and
        # the new registration is stamped with the version it was checked at.
        upd = client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={"updates": [{"source": "C", "target": "D", "cost": 1}]},
        )
        assert upd.json()["version"] == 3
        resp = client.post(
            f"/topologies/{topology_id}/registrations",
            json={
                "path": PATH,
                "label_limit": LABEL_LIMIT,
                "segments": reg["segments"],
            },
        )
        assert resp.status_code == 201, resp.text
        new_reg = resp.json()
        assert new_reg["topology_version"] == 3
        graph_v3 = store.version_graph(store.get_topology(topology_id), 3)
        validate_stack(
            graph_v3,
            PATH,
            [Segment.from_dict(s) for s in new_reg["segments"]],
            LABEL_LIMIT,
        )

    def test_concurrent_registrations_all_stamp_consistent_versions(
        self, client, topology_id
    ):
        planned = client.post(
            f"/topologies/{topology_id}/plans",
            json={"path": PATH, "label_limit": 3},
        ).json()
        stack = planned["segments"]

        def one_register(_: int) -> int:
            resp = client.post(
                f"/topologies/{topology_id}/registrations",
                json={"path": PATH, "label_limit": 3, "segments": stack},
            )
            return resp.status_code

        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(one_register, range(16)))
        assert all(s == 201 for s in statuses)
        rec = store.get_topology(topology_id)
        assert len(rec["registrations"]) == 16
        for reg in rec["registrations"].values():
            graph = rec["graph_versions"][reg["topology_version"]]
            validate_stack(
                graph,
                PATH,
                [Segment.from_dict(s) for s in reg["segments"]],
                3,
            )


# ---------------------------------------------------------------------------
# Revalidation version annotation
# ---------------------------------------------------------------------------
class TestRevalidateVersion:
    def test_response_and_history_use_actual_version(self, client, topology_id):
        planned = client.post(
            f"/topologies/{topology_id}/plans",
            json={"path": PATH, "label_limit": 3},
        ).json()
        reg = client.post(
            f"/topologies/{topology_id}/registrations",
            json={"path": PATH, "label_limit": 3, "segments": planned["segments"]},
        ).json()

        client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={"updates": [{"source": "C", "target": "D", "cost": 3}]},
        )
        body = client.post(
            f"/topologies/{topology_id}/registrations/{reg['id']}/revalidate"
        ).json()
        assert body["topology_version"] == 2
        assert body["status"] == "at_risk"

        kept = client.get(
            f"/topologies/{topology_id}/registrations/{reg['id']}"
        ).json()
        assert len(kept["history"]) == 1
        entry = kept["history"][0]
        assert entry["topology_version"] == 2
        assert entry["status"] == "at_risk"

        # The reported result is exactly what the v2 graph computes.
        graph_v2 = store.version_graph(store.get_topology(topology_id), 2)
        expected = revalidate(
            graph_v2, PATH, [Segment.from_dict(s) for s in reg["segments"]], 3
        )
        assert body["status"] == expected.status
        assert body["deviation"] == (
            expected.deviation.to_dict() if expected.deviation else None
        )
        assert body["alternative"]["label_count"] == expected.alternative.label_count
        assert body["alternative"]["topology_version"] == 2


# ---------------------------------------------------------------------------
# Concurrent interleaving stress (real threadpool execution via ASGI)
# ---------------------------------------------------------------------------
def test_concurrent_interleaving_every_result_matches_its_version():
    """Mixed plans / revalidations / registrations / price batches running at
    once.  Every response is checked against the retained immutable graph
    of the exact version it labels."""
    store.reset()

    async def scenario() -> tuple[str, str, list[dict], list[dict], list[int], list[int]]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://sr") as http:
            resp = await http.post("/topologies", json={"name": "stress", "edges": EDGES})
            assert resp.status_code == 201, resp.text
            tid = resp.json()["id"]

            planned = (
                await http.post(
                    f"/topologies/{tid}/plans",
                    json={"path": PATH, "label_limit": LABEL_LIMIT},
                )
            ).json()
            reg_resp = await http.post(
                f"/topologies/{tid}/registrations",
                json={
                    "path": PATH,
                    "label_limit": LABEL_LIMIT,
                    "segments": planned["segments"],
                },
            )
            assert reg_resp.status_code == 201, reg_resp.text
            rid = reg_resp.json()["id"]
            v1_stack = planned["segments"]

            problems: list[str] = []
            plan_bodies: list[dict] = []
            reval_bodies: list[dict] = []
            reg_statuses: list[int] = []
            list_statuses: list[int] = []
            good_versions: list[int] = []

            async def good_updater() -> None:
                # 12 atomic single-edge batches toggling C->D; versions are
                # assigned sequentially from 2 to 13.
                for cost in [3, 1, 3, 1, 3, 1, 3, 1, 3, 1, 3, 1]:
                    r = await http.post(
                        f"/topologies/{tid}/cost-updates",
                        json={
                            "updates": [{"source": "C", "target": "D", "cost": cost}]
                        },
                    )
                    if r.status_code != 200:
                        problems.append(f"good update {r.status_code}: {r.text}")
                    else:
                        good_versions.append(r.json()["version"])
                    await asyncio.sleep(0)

            async def bad_updater() -> None:
                # Batches that fail atomically: a valid-looking first update
                # followed by a link that does not exist.
                for _ in range(3):
                    r = await http.post(
                        f"/topologies/{tid}/cost-updates",
                        json={
                            "updates": [
                                {"source": "C", "target": "D", "cost": 9},
                                {"source": "NO", "target": "LINK", "cost": 1},
                            ]
                        },
                    )
                    if r.status_code != 400:
                        problems.append(f"bad batch expected 400 got {r.status_code}")
                    await asyncio.sleep(0)

            async def planner() -> None:
                for _ in range(40):
                    r = await http.post(
                        f"/topologies/{tid}/plans",
                        json={"path": PATH, "label_limit": LABEL_LIMIT},
                    )
                    if r.status_code != 200:
                        problems.append(f"plan {r.status_code}: {r.text}")
                    else:
                        plan_bodies.append(r.json())

            async def revalidator() -> None:
                for _ in range(20):
                    r = await http.post(
                        f"/topologies/{tid}/registrations/{rid}/revalidate"
                    )
                    if r.status_code != 200:
                        problems.append(f"revalidate {r.status_code}: {r.text}")
                    else:
                        reval_bodies.append(r.json())

            async def registrar() -> None:
                for _ in range(20):
                    r = await http.post(
                        f"/topologies/{tid}/registrations",
                        json={
                            "path": PATH,
                            "label_limit": LABEL_LIMIT,
                            "segments": v1_stack,
                        },
                    )
                    reg_statuses.append(r.status_code)

            async def lister() -> None:
                # Concurrent listing while registrations are being inserted:
                # must never raise/500 or iterate a resized mapping.
                for _ in range(25):
                    r = await http.get(
                        f"/topologies/{tid}/registrations"
                    )
                    list_statuses.append(r.status_code)
                    if r.status_code != 200:
                        problems.append(f"list registrations {r.status_code}: {r.text}")

            await asyncio.gather(
                good_updater(),
                bad_updater(),
                planner(),
                revalidator(),
                registrar(),
                lister(),
            )

            assert not problems, problems
            assert len(list_statuses) == 25 and all(s == 200 for s in list_statuses)
            return tid, rid, plan_bodies, reval_bodies, reg_statuses, good_versions

    tid, rid, plan_bodies, reval_bodies, reg_statuses, good_versions = asyncio.run(
        scenario()
    )

    # -- global state after the storm -------------------------------------
    topo = store.get_topology(tid)
    assert topo is not None
    snapshots = topo["graph_versions"]
    # 12 good batches -> versions 2..13; the 3 failed batches added none.
    assert good_versions == list(range(2, 14))
    assert sorted(snapshots) == list(range(1, 14))
    assert topo["version"] == 13
    assert topo["graph"].edge_cost("C", "D") == 1  # last scheduled cost

    # -- every plan matches the graph of its labelled version --------------
    assert len(plan_bodies) == 40
    for body in plan_bodies:
        v = body["topology_version"]
        assert v in snapshots
        expected = plan(snapshots[v], PATH, LABEL_LIMIT)
        assert body["feasible"] == expected.feasible
        assert body["label_count"] == expected.label_count
        if expected.feasible:
            assert body["segments"] == [s.to_dict() for s in expected.segments]
        else:
            assert body["segments"] is None

    # -- every revalidation matches its labelled version and history agrees -
    assert len(reval_bodies) == 20
    revalidated = topo["registrations"][rid]
    segs = [Segment.from_dict(s) for s in revalidated["segments"]]
    assert len(revalidated["history"]) == len(reval_bodies) == 20
    for body, entry in zip(reval_bodies, revalidated["history"]):
        v = body["topology_version"]
        assert entry["topology_version"] == v
        assert body["topology_version"] == v
        expected = revalidate(snapshots[v], PATH, segs, LABEL_LIMIT)
        assert body["status"] == expected.status
        assert entry["status"] == expected.status
        assert body["deviation"] == (
            expected.deviation.to_dict() if expected.deviation else None
        )
        if expected.status == "valid":
            assert expected.alternative is None
            assert body["alternative"] is None
        elif expected.alternative.feasible:
            assert body["alternative"]["segments"] == [
                s.to_dict() for s in expected.alternative.segments
            ]
            assert body["alternative"]["topology_version"] == v
        else:
            assert body["alternative"]["feasible"] is False

    # -- every concurrent registration is either a clean 400 or a 201
    #    stamped with a version whose graph accepts the submitted stack ----
    assert len(reg_statuses) == 20
    assert all(s in (201, 400) for s in reg_statuses)
    created = [s for s in reg_statuses if s == 201]
    # 1 initial registration + one per successful concurrent registration.
    assert len(topo["registrations"]) == 1 + len(created)
    for reg in topo["registrations"].values():
        v = reg["topology_version"]
        validate_stack(
            snapshots[v],
            PATH,
            [Segment.from_dict(s) for s in reg["segments"]],
            reg["label_limit"],
        )

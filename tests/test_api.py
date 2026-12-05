"""End-to-end API tests using FastAPI's TestClient."""
import pytest
from fastapi.testclient import TestClient

from app.main import app, store

EDGES = [
    {"source": "A", "target": "B", "cost": 1},
    {"source": "B", "target": "C", "cost": 1},
    {"source": "C", "target": "D", "cost": 1},
    {"source": "A", "target": "E", "cost": 2},
    {"source": "E", "target": "D", "cost": 2},
]
PATH = ["A", "B", "C", "D"]


@pytest.fixture()
def client():
    store.reset()
    return TestClient(app)


@pytest.fixture()
def topology_id(client):
    resp = client.post("/topologies", json={"name": "demo", "edges": EDGES})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def plan_path(client, tid, limit=3):
    resp = client.post(
        f"/topologies/{tid}/plans", json={"path": PATH, "label_limit": limit}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestTopology:
    def test_create_and_get(self, client, topology_id):
        resp = client.get(f"/topologies/{topology_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["version"] == 1
        assert set(body["nodes"]) == {"A", "B", "C", "D", "E"}
        assert len(body["edges"]) == 5

    def test_unknown_topology_404(self, client):
        assert client.get("/topologies/nope").status_code == 404

    def test_invalid_cost_rejected(self, client):
        resp = client.post(
            "/topologies",
            json={"name": "bad", "edges": [{"source": "A", "target": "B", "cost": 0}]},
        )
        assert resp.status_code == 422


class TestPlan:
    def test_plan_minimal_stack(self, client, topology_id):
        body = plan_path(client, topology_id)
        assert body["feasible"]
        assert body["label_count"] == 1
        assert body["segments"] == [
            {"type": "node", "source": "A", "target": "D", "hops": PATH}
        ]

    def test_plan_infeasible(self, client, topology_id):
        # Force ECMP to D so the one-label node segment A->D breaks.
        client.post(
            "/topologies/{}/cost-updates".format(topology_id),
            json={"updates": [{"source": "E", "target": "D", "cost": 1}]},
        )
        # A->D now has two equal-cost shortest paths (via B,C and via E),
        # so the best stack is node A->C + node C->D = 2 labels.
        body = plan_path(client, topology_id, limit=1)
        assert not body["feasible"]
        assert body["min_labels_required"] == 2
        assert "no solution" in body["detail"]

    def test_plan_unknown_link_400(self, client, topology_id):
        resp = client.post(
            f"/topologies/{topology_id}/plans",
            json={"path": ["A", "Z"], "label_limit": 3},
        )
        assert resp.status_code == 400


class TestRegistrationAndRevalidation:
    def register(self, client, tid, limit=3):
        planned = plan_path(client, tid, limit)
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

    def test_full_lifecycle(self, client, topology_id):
        reg = self.register(client, topology_id)
        assert reg["topology_version"] == 1
        assert reg["history"] == []

        # Re-price: specified line A-B-C-D becomes 5, detour A-E-D is 4.
        resp = client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={"updates": [{"source": "C", "target": "D", "cost": 3}]},
        )
        assert resp.status_code == 200
        assert resp.json()["version"] == 2

        resp = client.post(
            f"/topologies/{topology_id}/registrations/{reg['id']}/revalidate"
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "at_risk"
        assert body["topology_version"] == 2
        dev = body["deviation"]
        assert dev["hop_index"] == 0
        assert dev["from_node"] == "A"
        assert dev["expected_next"] == "B"
        assert dev["alternative_next"] == "E"
        alt = body["alternative"]
        assert alt["feasible"]
        assert alt["label_count"] == 2

        # Original registration is preserved untouched, with audit history.
        resp = client.get(f"/topologies/{topology_id}/registrations/{reg['id']}")
        kept = resp.json()
        assert kept["segments"] == reg["segments"]
        assert kept["topology_version"] == 1
        assert len(kept["history"]) == 1
        assert kept["history"][0]["status"] == "at_risk"

        # Revert the price: the original stack is safe again.
        client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={"updates": [{"source": "C", "target": "D", "cost": 1}]},
        )
        resp = client.post(
            f"/topologies/{topology_id}/registrations/{reg['id']}/revalidate"
        )
        assert resp.json()["status"] == "valid"
        assert resp.json()["deviation"] is None

    def test_revalidate_no_alternative(self, client, topology_id):
        reg = self.register(client, topology_id, limit=1)
        client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={"updates": [{"source": "C", "target": "D", "cost": 3}]},
        )
        resp = client.post(
            f"/topologies/{topology_id}/registrations/{reg['id']}/revalidate"
        )
        body = resp.json()
        assert body["status"] == "at_risk"
        assert not body["alternative"]["feasible"]
        assert "no alternative" in body["detail"]

    def test_register_invalid_stack_400(self, client, topology_id):
        resp = client.post(
            f"/topologies/{topology_id}/registrations",
            json={
                "path": PATH,
                "label_limit": 3,
                "segments": [
                    {"type": "node", "source": "A", "target": "C", "hops": ["A", "B", "C"]}
                ],
            },
        )
        assert resp.status_code == 400  # does not cover the whole path

    def test_unknown_registration_404(self, client, topology_id):
        resp = client.post(
            f"/topologies/{topology_id}/registrations/nope/revalidate"
        )
        assert resp.status_code == 404

    def test_cost_update_unknown_link_400(self, client, topology_id):
        resp = client.post(
            f"/topologies/{topology_id}/cost-updates",
            json={"updates": [{"source": "X", "target": "Y", "cost": 1}]},
        )
        assert resp.status_code == 400


class TestMeta:
    def test_health(self, client):
        assert client.get("/health").json() == {"status": "ok"}

    def test_docs_available(self, client):
        assert client.get("/docs").status_code == 200
        assert client.get("/openapi.json").status_code == 200

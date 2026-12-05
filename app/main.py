"""FastAPI application: offline segment-routing orchestration."""
from __future__ import annotations

from fastapi import FastAPI, HTTPException

from .models import (
    CostUpdateRequest,
    CostUpdateResponse,
    PlanRequest,
    PlanResponse,
    RegistrationCreate,
    RegistrationResponse,
    RevalidateResponse,
    TopologyCreate,
    TopologyResponse,
)
from .sr import Graph, GraphError, Segment, plan, revalidate
from .store import Store

app = FastAPI(
    title="Offline Segment Routing Orchestrator",
    summary=(
        "Plan minimum-label segment stacks that realise a specified "
        "hop-by-hop line, register adopted stacks, and re-validate them "
        "after link re-pricing."
    ),
    version="1.0.0",
)
store = Store()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _topology_or_404(topology_id: str) -> dict:
    topo = store.get_topology(topology_id)
    if topo is None:
        raise HTTPException(status_code=404, detail=f"unknown topology {topology_id!r}")
    return topo


def _registration_or_404(topo: dict, registration_id: str) -> dict:
    reg = store.get_registration(topo, registration_id)
    if reg is None:
        raise HTTPException(
            status_code=404, detail=f"unknown registration {registration_id!r}"
        )
    return reg


def _topology_response(
    rec: dict, *, version: int | None = None, graph: Graph | None = None
) -> TopologyResponse:
    graph = rec["graph"] if graph is None else graph
    version = rec["version"] if version is None else version
    return TopologyResponse(
        id=rec["id"],
        name=rec["name"],
        version=version,
        nodes=graph.nodes(),
        edges=graph.edges(),
        created_at=rec["created_at"],
    )


def _registration_response(reg: dict) -> RegistrationResponse:
    return RegistrationResponse(
        id=reg["id"],
        topology_id=reg["topology_id"],
        path=reg["path"],
        label_limit=reg["label_limit"],
        segments=reg["segments"],
        topology_version=reg["topology_version"],
        created_at=reg["created_at"],
        # Copy so a concurrent revalidation append cannot mutate the list
        # while pydantic is serialising this response.
        history=[dict(entry) for entry in reg["history"]],
    )


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def root() -> dict:
    return {
        "service": "offline segment routing orchestrator",
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/topologies", status_code=201, response_model=TopologyResponse)
def create_topology(body: TopologyCreate) -> TopologyResponse:
    """Register a directed topology with positive integer link costs."""
    graph = Graph()
    try:
        for edge in body.edges:
            graph.add_edge(edge.source, edge.target, edge.cost)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _topology_response(store.create_topology(body.name, graph))


@app.get("/topologies/{topology_id}", response_model=TopologyResponse)
def get_topology(topology_id: str) -> TopologyResponse:
    topo = _topology_or_404(topology_id)
    # version and edges come from one pinned complete snapshot.
    version, graph = store.snapshot(topo)
    return _topology_response(topo, version=version, graph=graph)


@app.post("/topologies/{topology_id}/plans", response_model=PlanResponse)
def create_plan(topology_id: str, body: PlanRequest) -> PlanResponse:
    """Compute a minimum-label segment stack for a specified line.

    Adjacency segments follow the specified hop; a node segment is used
    only when every shortest path to its target matches the specified
    sub-path.  Returns the stack and its label count, or reports that no
    stack fits within the label limit.
    """
    topo = _topology_or_404(topology_id)
    # Pin one complete version for the whole computation; a cost-update
    # batch committing concurrently cannot mix old and new costs into it.
    version, graph = store.snapshot(topo)
    try:
        result = plan(graph, body.path, body.label_limit)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PlanResponse(**result.to_dict(), topology_version=version)


@app.post(
    "/topologies/{topology_id}/registrations",
    status_code=201,
    response_model=RegistrationResponse,
)
def create_registration(
    topology_id: str, body: RegistrationCreate
) -> RegistrationResponse:
    """Register an adopted segment stack (validated against current costs).

    Validation, the version stamp and persistence happen atomically in the
    store: the stack is checked against exactly the topology version that
    is recorded on the new registration.  A stack that does not apply to
    the current complete topology is rejected with 400 and nothing is
    saved.
    """
    topo = _topology_or_404(topology_id)
    try:
        segments = [Segment.from_dict(s.model_dump()) for s in body.segments]
        reg = store.create_registration(
            topo, body.path, body.label_limit, segments
        )
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _registration_response(reg)


@app.get(
    "/topologies/{topology_id}/registrations",
    response_model=list[RegistrationResponse],
)
def list_registrations(topology_id: str) -> list[RegistrationResponse]:
    topo = _topology_or_404(topology_id)
    return [_registration_response(r) for r in store.list_registrations(topo)]


@app.get(
    "/topologies/{topology_id}/registrations/{registration_id}",
    response_model=RegistrationResponse,
)
def get_registration(topology_id: str, registration_id: str) -> RegistrationResponse:
    """Fetch the original registered stack (kept for audit) plus its
    revalidation history."""
    topo = _topology_or_404(topology_id)
    return _registration_response(_registration_or_404(topo, registration_id))


@app.post("/topologies/{topology_id}/cost-updates", response_model=CostUpdateResponse)
def update_costs(topology_id: str, body: CostUpdateRequest) -> CostUpdateResponse:
    """Re-price existing links; bumps the topology version."""
    topo = _topology_or_404(topology_id)
    updates = [(u.source, u.target, u.cost) for u in body.updates]
    try:
        version = store.apply_cost_updates(topo, updates)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CostUpdateResponse(
        topology_id=topology_id, version=version, applied=len(updates)
    )


@app.post(
    "/topologies/{topology_id}/registrations/{registration_id}/revalidate",
    response_model=RevalidateResponse,
)
def revalidate_registration(topology_id: str, registration_id: str) -> RevalidateResponse:
    """Re-check a registered stack against the current costs.

    If the original stack may drift off the specified line, the response
    pinpoints the earliest possibly deviating hop and carries an
    alternative stack (or reports that none fits the label limit).  The
    original registration is kept unchanged for audit.
    """
    topo = _topology_or_404(topology_id)
    reg = _registration_or_404(topo, registration_id)
    # The whole revalidation — deviation scan AND alternative planning —
    # runs against this one pinned complete version.  The version recorded
    # in the audit entry and returned to the caller is exactly this one.
    used_version, graph = store.snapshot(topo)
    segments = [Segment.from_dict(s) for s in reg["segments"]]
    try:
        result = revalidate(graph, reg["path"], segments, reg["label_limit"])
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    store.append_history(
        reg,
        {
            "topology_version": used_version,
            "status": result.status,
            "deviation": result.deviation.to_dict() if result.deviation else None,
        },
    )

    if result.status == "valid":
        detail = "registered stack still realises the specified line under current costs"
        alternative = None
    else:
        assert result.alternative is not None
        alternative = PlanResponse(
            **result.alternative.to_dict(), topology_version=used_version
        )
        if result.alternative.feasible:
            detail = (
                "registered stack may deviate from the specified line; "
                "an alternative stack is provided"
            )
        else:
            detail = (
                "registered stack may deviate from the specified line and "
                "no alternative stack fits within the label limit"
            )
    return RevalidateResponse(
        registration_id=reg["id"],
        topology_id=topo["id"],
        topology_version=used_version,
        status=result.status,
        deviation=result.deviation.to_dict() if result.deviation else None,
        alternative=alternative,
        detail=detail,
    )

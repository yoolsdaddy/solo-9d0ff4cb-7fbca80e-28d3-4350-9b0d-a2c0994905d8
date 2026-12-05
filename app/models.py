"""Pydantic schemas for the HTTP API."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class EdgeIn(BaseModel):
    source: str = Field(min_length=1, examples=["A"])
    target: str = Field(min_length=1, examples=["B"])
    cost: int = Field(gt=0, examples=[10])


class TopologyCreate(BaseModel):
    name: str = Field(min_length=1, examples=["backbone"])
    edges: list[EdgeIn] = Field(min_length=1)


class TopologyResponse(BaseModel):
    id: str
    name: str
    version: int
    nodes: list[str]
    edges: list[EdgeIn]
    created_at: str


class PlanRequest(BaseModel):
    path: list[str] = Field(
        min_length=2,
        description="Specified hop-by-hop line, as an ordered node list.",
        examples=[["A", "B", "C", "D"]],
    )
    label_limit: int = Field(
        ge=1, description="Maximum labels the ingress device can push.", examples=[3]
    )


class SegmentModel(BaseModel):
    type: Literal["node", "adjacency"]
    source: str
    target: str
    hops: list[str] = Field(
        min_length=2, description="Specified sub-path this segment covers."
    )


class PlanResponse(BaseModel):
    feasible: bool
    label_count: Optional[int]
    min_labels_required: int
    segments: Optional[list[SegmentModel]]
    detail: str
    # The single complete topology version this plan was computed from.
    # Always paired with the costs of that version; never a half-applied
    # re-pricing batch.
    topology_version: Optional[int] = None


class RegistrationCreate(BaseModel):
    path: list[str] = Field(min_length=2)
    label_limit: int = Field(ge=1)
    segments: list[SegmentModel] = Field(min_length=1)


class RegistrationResponse(BaseModel):
    id: str
    topology_id: str
    path: list[str]
    label_limit: int
    segments: list[SegmentModel]
    topology_version: int
    created_at: str
    history: list[dict]


class CostUpdateRequest(BaseModel):
    updates: list[EdgeIn] = Field(
        min_length=1, description="New costs for existing links."
    )


class CostUpdateResponse(BaseModel):
    topology_id: str
    version: int
    applied: int


class DeviationModel(BaseModel):
    segment_index: int
    hop_index: int
    from_node: str
    expected_next: Optional[str]
    alternative_next: Optional[str]
    reason: str


class RevalidateResponse(BaseModel):
    registration_id: str
    topology_id: str
    topology_version: int
    status: Literal["valid", "at_risk"]
    deviation: Optional[DeviationModel]
    alternative: Optional[PlanResponse]
    detail: str

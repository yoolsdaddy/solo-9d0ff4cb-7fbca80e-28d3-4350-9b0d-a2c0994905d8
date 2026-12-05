"""Offline segment-routing planning core (SR-MPLS style).

Terminology
-----------
- *Specified path*: the hop-by-hop node sequence the network operator
  requires traffic to follow (e.g. a cross-datacenter backup line).
- *Adjacency segment*: pins exactly one hop (one directed link).  It always
  follows the specified hop and can never deviate.
- *Node segment*: steers traffic to a target node along the IGP shortest
  path(s).  It is usable only when *every* shortest path from the current
  position to the target equals the specified sub-path, i.e. the specified
  sub-path is the unique shortest path.  With ECMP any extra equal-cost
  route might take the traffic off the specified line, so the segment is
  rejected in that case.

The planner minimises the number of labels (segment stack depth); a plan is
feasible when the minimum does not exceed the ingress label limit.
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Optional

INF = float("inf")

ADJACENCY = "adjacency"
NODE = "node"


class GraphError(ValueError):
    """Raised for invalid topology, path or segment-stack input."""


class Graph:
    """Directed graph with positive integer link costs.

    Parallel edges between the same ordered pair collapse to the minimum
    cost: they are indistinguishable for shortest-path purposes.
    """

    def __init__(self) -> None:
        self._adj: dict[str, dict[str, int]] = {}

    def copy(self) -> "Graph":
        """Return an independent deep-ish copy (costs are immutable ints).

        Published topology versions are treated as immutable snapshots, so a
        re-pricing batch builds its candidate on a copy and only swaps it in
        once every update has been validated.
        """
        cloned = Graph()
        cloned._adj = {u: dict(neighbours) for u, neighbours in self._adj.items()}
        return cloned

    # -- construction --------------------------------------------------
    def add_edge(self, source: str, target: str, cost: int) -> None:
        if source == target:
            raise GraphError(f"self-loop on node {source!r} is not allowed")
        self._check_cost(cost)
        self._adj.setdefault(source, {})
        self._adj.setdefault(target, {})
        current = self._adj[source].get(target)
        self._adj[source][target] = cost if current is None else min(current, cost)

    def set_cost(self, source: str, target: str, cost: int) -> None:
        """Change the cost of an existing link (used for re-pricing)."""
        self._check_cost(cost)
        if not self.has_edge(source, target):
            raise GraphError(f"no link {source!r} -> {target!r} in topology")
        self._adj[source][target] = cost

    @staticmethod
    def _check_cost(cost: int) -> None:
        if not isinstance(cost, int) or isinstance(cost, bool) or cost <= 0:
            raise GraphError("link cost must be a positive integer")

    # -- inspection ----------------------------------------------------
    def has_edge(self, source: str, target: str) -> bool:
        return target in self._adj.get(source, {})

    def edge_cost(self, source: str, target: str) -> int:
        try:
            return self._adj[source][target]
        except KeyError:
            raise GraphError(f"no link {source!r} -> {target!r} in topology") from None

    def neighbors(self, source: str) -> dict[str, int]:
        return self._adj.get(source, {})

    def nodes(self) -> list[str]:
        return sorted(self._adj)

    def edges(self) -> list[dict]:
        return [
            {"source": u, "target": v, "cost": c}
            for u in sorted(self._adj)
            for v, c in sorted(self._adj[u].items())
        ]

    # -- shortest paths -------------------------------------------------
    def shortest_paths_from(self, src: str) -> tuple[dict[str, int], dict[str, int]]:
        """Dijkstra from ``src``.

        Returns ``(dist, count)`` where ``count[x]`` is the number of
        shortest paths from ``src`` to ``x``, capped at 2 (the planner only
        needs to distinguish "unique" from "multiple").
        """
        dist: dict[str, int] = {src: 0}
        count: dict[str, int] = {src: 1}
        visited: set[str] = set()
        pq: list[tuple[int, str]] = [(0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if u in visited:
                continue
            visited.add(u)
            for w, c in self._adj.get(u, {}).items():
                if w in visited:
                    # Positive costs: a visited node already has its final,
                    # strictly smaller distance, so it can no longer be an
                    # equal-cost predecessor of anything.
                    continue
                nd = d + c
                if nd < dist.get(w, INF):
                    dist[w] = nd
                    count[w] = count[u]
                    heapq.heappush(pq, (nd, w))
                elif nd == dist[w]:
                    count[w] = min(2, count[w] + count[u])
        return dist, count

    def distances_to(self, dst: str) -> dict[str, int]:
        """Shortest distance from every node to ``dst`` (Dijkstra on the
        reversed graph)."""
        radj: dict[str, list[tuple[str, int]]] = {}
        for u, nbrs in self._adj.items():
            radj.setdefault(u, [])
            for w, c in nbrs.items():
                radj.setdefault(w, []).append((u, c))
        dist: dict[str, int] = {dst: 0}
        visited: set[str] = set()
        pq: list[tuple[int, str]] = [(0, dst)]
        while pq:
            d, u = heapq.heappop(pq)
            if u in visited:
                continue
            visited.add(u)
            for w, c in radj.get(u, []):
                if w in visited:
                    continue
                nd = d + c
                if nd < dist.get(w, INF):
                    dist[w] = nd
                    heapq.heappush(pq, (nd, w))
        return dist


# ---------------------------------------------------------------------------
# Segments
# ---------------------------------------------------------------------------
@dataclass
class Segment:
    kind: str        # "node" | "adjacency"
    source: str      # node where the segment starts
    target: str      # node the segment delivers traffic to
    hops: list[str]  # the specified sub-path this segment covers

    def to_dict(self) -> dict:
        return {
            "type": self.kind,
            "source": self.source,
            "target": self.target,
            "hops": list(self.hops),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Segment":
        kind = data.get("type") or data.get("kind")
        if kind not in (ADJACENCY, NODE):
            raise GraphError(f"unknown segment type: {kind!r}")
        source = data.get("source")
        target = data.get("target")
        if not source or not target:
            raise GraphError("segment requires source and target")
        hops = list(data.get("hops") or [source, target])
        if len(hops) < 2 or hops[0] != source or hops[-1] != target:
            raise GraphError("segment hops must start at source and end at target")
        if kind == ADJACENCY and len(hops) != 2:
            raise GraphError("an adjacency segment covers exactly one hop")
        return cls(kind=kind, source=source, target=target, hops=hops)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------
@dataclass
class PlanResult:
    feasible: bool
    segments: list[Segment]
    label_count: Optional[int]
    min_labels_required: int
    detail: str

    def to_dict(self) -> dict:
        return {
            "feasible": self.feasible,
            "label_count": self.label_count,
            "min_labels_required": self.min_labels_required,
            "segments": [s.to_dict() for s in self.segments] if self.feasible else None,
            "detail": self.detail,
        }


def path_prefix_costs(graph: Graph, path: list[str]) -> list[int]:
    """Cumulative cost along the specified path; validates that every hop
    is an existing link."""
    if len(path) < 2:
        raise GraphError("path must contain at least two nodes")
    prefix = [0]
    for u, v in zip(path, path[1:]):
        prefix.append(prefix[-1] + graph.edge_cost(u, v))
    return prefix


def node_segment_usable(
    graph: Graph,
    path: list[str],
    prefix: list[int],
    i: int,
    k: int,
    sp_cache: dict[int, tuple[dict[str, int], dict[str, int]]],
) -> bool:
    """True iff the specified sub-path ``path[i..k]`` is the *unique*
    shortest path from ``path[i]`` to ``path[k]`` under current costs."""
    if i not in sp_cache:
        sp_cache[i] = graph.shortest_paths_from(path[i])
    dist, count = sp_cache[i]
    target = path[k]
    return dist.get(target) == prefix[k] - prefix[i] and count.get(target) == 1


def plan(graph: Graph, path: list[str], label_limit: int) -> PlanResult:
    """Compute a minimum-label segment stack realising ``path``.

    DP over path positions: ``dp[k]`` = minimum labels to cover the first
    ``k`` hops.  Transitions: an adjacency segment over one hop (always
    available), or a node segment ``i -> k`` when usable.  Ties are broken
    in favour of node segments, longest jump first.
    """
    if label_limit < 1:
        raise GraphError("label limit must be a positive integer")
    prefix = path_prefix_costs(graph, path)
    n = len(path) - 1
    big = n + 1
    dp = [big] * (n + 1)
    dp[0] = 0
    choice: list[Optional[tuple[int, str]]] = [None] * (n + 1)
    sp_cache: dict[int, tuple[dict[str, int], dict[str, int]]] = {}
    for k in range(1, n + 1):
        best = dp[k - 1] + 1
        ch = (k - 1, ADJACENCY)
        for i in range(k):  # ascending i: the longest node jump wins ties
            if dp[i] + 1 > best:
                continue
            if not node_segment_usable(graph, path, prefix, i, k, sp_cache):
                continue
            if dp[i] + 1 < best or ch[1] == ADJACENCY:
                best = dp[i] + 1
                ch = (i, NODE)
        dp[k] = best
        choice[k] = ch

    min_labels = dp[n]
    segments: list[Segment] = []
    pos = n
    while pos > 0:
        i, kind = choice[pos]
        segments.append(Segment(kind, path[i], path[pos], path[i:pos + 1]))
        pos = i
    segments.reverse()

    if min_labels > label_limit:
        return PlanResult(
            feasible=False,
            segments=[],
            label_count=None,
            min_labels_required=min_labels,
            detail=(
                f"no solution: the specified path needs at least {min_labels} "
                f"label(s), exceeding the limit of {label_limit}"
            ),
        )
    return PlanResult(
        feasible=True,
        segments=segments,
        label_count=min_labels,
        min_labels_required=min_labels,
        detail=(
            f"path realised with {min_labels} label(s), "
            f"within the limit of {label_limit}"
        ),
    )


# ---------------------------------------------------------------------------
# Revalidation of a registered stack after re-pricing
# ---------------------------------------------------------------------------
@dataclass
class Deviation:
    segment_index: int
    hop_index: int                 # position on the specified path
    from_node: str                 # path[hop_index]
    expected_next: Optional[str]   # path[hop_index + 1]
    alternative_next: Optional[str]
    reason: str

    def to_dict(self) -> dict:
        return {
            "segment_index": self.segment_index,
            "hop_index": self.hop_index,
            "from_node": self.from_node,
            "expected_next": self.expected_next,
            "alternative_next": self.alternative_next,
            "reason": self.reason,
        }


@dataclass
class RevalidationResult:
    status: str  # "valid" | "at_risk"
    deviation: Optional[Deviation]
    alternative: Optional[PlanResult]


def find_earliest_deviation(
    graph: Graph,
    path: list[str],
    prefix: list[int],
    seg_start: int,
    seg_end: int,
    segment_index: int,
) -> Deviation:
    """Earliest hop where traffic on the node segment
    ``path[seg_start] -> path[seg_end]`` may leave the specified path.

    If a shortest path from src to dst first differs from the specified
    sub-path at position ``j``, then the specified prefix to ``path[j]`` is
    itself a shortest path and some link ``(path[j], w)`` with
    ``w != path[j+1]`` lies on a shortest src->dst path.  Scanning ``j``
    ascending therefore finds the earliest possibly-deviating hop.
    """
    src, dst = path[seg_start], path[seg_end]
    dist_s, _ = graph.shortest_paths_from(src)
    dist_t = graph.distances_to(dst)
    total = dist_s.get(dst)
    if total is None:
        return Deviation(
            segment_index,
            seg_start,
            src,
            path[seg_start + 1] if seg_start + 1 < len(path) else None,
            None,
            f"target {dst!r} is unreachable from {src!r}; "
            "the segment cannot be followed",
        )
    for j in range(seg_start, seg_end):
        u = path[j]
        du = dist_s.get(u)
        if du is None or du != prefix[j] - prefix[seg_start]:
            # Defensive fallback: the alternative-link test below is
            # guaranteed to fire at an earlier hop in this situation.
            return Deviation(
                segment_index,
                j,
                u,
                path[j + 1],
                None,
                f"the specified prefix to {u!r} is no longer a shortest path",
            )
        for w, c in sorted(graph.neighbors(u).items()):
            if w == path[j + 1]:
                continue
            dw = dist_t.get(w)
            if dw is not None and du + c + dw == total:
                return Deviation(
                    segment_index,
                    j,
                    u,
                    path[j + 1],
                    w,
                    f"under current costs a shortest path may divert via "
                    f"link {u!r} -> {w!r} instead of {u!r} -> {path[j + 1]!r}",
                )
    # Defensive fallback (unreachable in theory).
    return Deviation(
        segment_index,
        seg_start,
        src,
        path[seg_start + 1] if seg_start + 1 < len(path) else None,
        None,
        "the segment is no longer guaranteed to follow the specified path",
    )


def validate_stack(
    graph: Graph, path: list[str], segments: list[Segment], label_limit: int
) -> None:
    """Raise ``GraphError`` unless ``segments`` realise ``path`` hop by hop
    within ``label_limit`` under current costs.  Used when a stack is
    registered."""
    if not segments:
        raise GraphError("segment stack is empty")
    if len(segments) > label_limit:
        raise GraphError(
            f"stack depth {len(segments)} exceeds label limit {label_limit}"
        )
    prefix = path_prefix_costs(graph, path)
    n = len(path) - 1
    sp_cache: dict[int, tuple[dict[str, int], dict[str, int]]] = {}
    pos = 0
    for idx, seg in enumerate(segments):
        m = len(seg.hops) - 1
        if seg.hops != path[pos:pos + m + 1]:
            raise GraphError(
                f"segment #{idx} ({seg.source!r} -> {seg.target!r}) does not "
                f"match the specified path at hop {pos}"
            )
        if seg.kind == ADJACENCY:
            graph.edge_cost(seg.source, seg.target)  # raises if link is gone
        elif not node_segment_usable(graph, path, prefix, pos, pos + m, sp_cache):
            raise GraphError(
                f"node segment #{idx} ({seg.source!r} -> {seg.target!r}) is "
                "not usable: not every shortest path matches the specified path"
            )
        pos += m
    if pos != n:
        raise GraphError("segment stack does not cover the whole specified path")


def revalidate(
    graph: Graph, path: list[str], segments: list[Segment], label_limit: int
) -> RevalidationResult:
    """Re-check a registered stack against current costs.

    Adjacency segments pin their link and never deviate.  Node segments are
    re-checked; on the first unsafe one, report the earliest possibly
    deviating hop and compute an alternative stack under the new costs.
    """
    prefix = path_prefix_costs(graph, path)
    sp_cache: dict[int, tuple[dict[str, int], dict[str, int]]] = {}
    pos = 0
    for idx, seg in enumerate(segments):
        m = len(seg.hops) - 1
        if seg.hops != path[pos:pos + m + 1]:
            raise GraphError(
                f"registered segment #{idx} no longer matches the recorded path"
            )
        if seg.kind == ADJACENCY:
            graph.edge_cost(seg.source, seg.target)
        else:
            k = pos + m
            if not node_segment_usable(graph, path, prefix, pos, k, sp_cache):
                deviation = find_earliest_deviation(graph, path, prefix, pos, k, idx)
                alternative = plan(graph, path, label_limit)
                return RevalidationResult("at_risk", deviation, alternative)
        pos += m
    return RevalidationResult("valid", None, None)

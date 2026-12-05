"""Unit tests for the planning / revalidation core."""
import pytest

from app.sr import (
    ADJACENCY,
    NODE,
    Graph,
    GraphError,
    Segment,
    find_earliest_deviation,
    path_prefix_costs,
    plan,
    revalidate,
    validate_stack,
)


def make_graph(edges):
    g = Graph()
    for u, v, c in edges:
        g.add_edge(u, v, c)
    return g


# Specified line A -> B -> C -> D.  The detour A -> E -> D is more
# expensive at first, so the whole line is the unique shortest path.
DEMO_EDGES = [
    ("A", "B", 1),
    ("B", "C", 1),
    ("C", "D", 1),
    ("A", "E", 2),
    ("E", "D", 2),
]
DEMO_PATH = ["A", "B", "C", "D"]


class TestGraph:
    def test_rejects_non_positive_cost(self):
        g = Graph()
        with pytest.raises(GraphError):
            g.add_edge("A", "B", 0)
        with pytest.raises(GraphError):
            g.add_edge("A", "B", -3)

    def test_rejects_self_loop(self):
        g = Graph()
        with pytest.raises(GraphError):
            g.add_edge("A", "A", 1)

    def test_parallel_edges_collapse_to_min(self):
        g = make_graph([("A", "B", 5), ("A", "B", 2)])
        assert g.edge_cost("A", "B") == 2

    def test_set_cost_requires_existing_edge(self):
        g = make_graph([("A", "B", 1)])
        with pytest.raises(GraphError):
            g.set_cost("B", "A", 1)

    def test_shortest_path_counting_caps_at_two(self):
        # Two equal-cost routes A->C: via B and via D.
        g = make_graph([("A", "B", 1), ("B", "C", 1), ("A", "D", 1), ("D", "C", 1)])
        dist, count = g.shortest_paths_from("A")
        assert dist["C"] == 2
        assert count["C"] == 2  # not unique

    def test_distances_to(self):
        g = make_graph(DEMO_EDGES)
        dist = g.distances_to("D")
        assert dist["A"] == 3
        assert dist["E"] == 2


class TestPlan:
    def test_single_node_segment_when_unique_shortest_path(self):
        g = make_graph(DEMO_EDGES)
        result = plan(g, DEMO_PATH, label_limit=3)
        assert result.feasible
        assert result.label_count == 1
        assert len(result.segments) == 1
        seg = result.segments[0]
        assert seg.kind == NODE
        assert (seg.source, seg.target) == ("A", "D")
        assert seg.hops == DEMO_PATH

    def test_ecmp_blocks_multi_hop_node_segment(self):
        # Diamond with equal-cost branches: no node segment may span the
        # B-hop, so every emitted segment covers exactly one hop.
        g = make_graph(
            [("A", "B", 1), ("B", "C", 1), ("A", "D", 1), ("D", "C", 1)]
        )
        result = plan(g, ["A", "B", "C"], label_limit=5)
        assert result.feasible
        assert result.label_count == 2
        assert all(len(s.hops) == 2 for s in result.segments)

    def test_mixed_stack(self):
        # Unique prefix A->B->C->D, then C->D->E and C->F->E... adjusted:
        # ECMP only on the C->E section, so a node segment may span A..D.
        g = make_graph(
            [
                ("A", "B", 1),
                ("B", "C", 1),
                ("C", "D", 1),
                ("D", "E", 1),
                ("C", "F", 1),
                ("F", "E", 1),
            ]
        )
        result = plan(g, ["A", "B", "C", "D", "E"], label_limit=5)
        assert result.feasible
        assert result.label_count == 2  # node A->D + one hop D->E
        assert result.segments[0].kind == NODE
        assert result.segments[0].hops == ["A", "B", "C", "D"]
        assert result.segments[1].hops == ["D", "E"]

    def test_label_limit_infeasible_reports_minimum(self):
        g = make_graph(
            [("A", "B", 1), ("B", "C", 1), ("A", "D", 1), ("D", "C", 1)]
        )
        result = plan(g, ["A", "B", "C"], label_limit=1)
        assert not result.feasible
        assert result.label_count is None
        assert result.min_labels_required == 2
        assert "no solution" in result.detail

    def test_unknown_hop_rejected(self):
        g = make_graph(DEMO_EDGES)
        with pytest.raises(GraphError):
            plan(g, ["A", "Z"], label_limit=3)

    def test_longest_node_jump_preferred_on_ties(self):
        # Node A->C and node A->B + node B->C both cost 2 labels over the
        # first two hops; the planner must emit the single longer jump.
        g = make_graph(DEMO_EDGES)
        result = plan(g, ["A", "B", "C"], label_limit=5)
        assert result.label_count == 1
        assert result.segments[0].hops == ["A", "B", "C"]


class TestValidateStack:
    def test_accepts_valid_stack(self):
        g = make_graph(DEMO_EDGES)
        seg = Segment(NODE, "A", "D", DEMO_PATH)
        validate_stack(g, DEMO_PATH, [seg], label_limit=2)  # no raise

    def test_rejects_stack_over_limit(self):
        g = make_graph(DEMO_EDGES)
        segs = [
            Segment(ADJACENCY, "A", "B", ["A", "B"]),
            Segment(ADJACENCY, "B", "C", ["B", "C"]),
            Segment(ADJACENCY, "C", "D", ["C", "D"]),
        ]
        with pytest.raises(GraphError, match="label limit"):
            validate_stack(g, DEMO_PATH, segs, label_limit=2)

    def test_rejects_unusable_node_segment(self):
        g = make_graph(
            [("A", "B", 1), ("B", "C", 1), ("A", "D", 1), ("D", "C", 1)]
        )
        seg = Segment(NODE, "A", "C", ["A", "B", "C"])
        with pytest.raises(GraphError, match="not usable"):
            validate_stack(g, ["A", "B", "C"], [seg], label_limit=3)

    def test_rejects_stack_not_covering_path(self):
        g = make_graph(DEMO_EDGES)
        seg = Segment(NODE, "A", "C", ["A", "B", "C"])
        with pytest.raises(GraphError, match="cover"):
            validate_stack(g, DEMO_PATH, [seg], label_limit=3)


class TestRevalidate:
    def registered_stack(self, g, path, limit):
        result = plan(g, path, limit)
        assert result.feasible
        validate_stack(g, path, result.segments, limit)
        return result.segments

    def test_valid_when_costs_unchanged(self):
        g = make_graph(DEMO_EDGES)
        segs = self.registered_stack(g, DEMO_PATH, 3)
        outcome = revalidate(g, DEMO_PATH, segs, 3)
        assert outcome.status == "valid"
        assert outcome.deviation is None

    def test_valid_after_irrelevant_reprice(self):
        g = make_graph(DEMO_EDGES)
        segs = self.registered_stack(g, DEMO_PATH, 3)
        g.set_cost("E", "D", 5)  # detour even worse
        outcome = revalidate(g, DEMO_PATH, segs, 3)
        assert outcome.status == "valid"

    def test_earliest_deviation_at_segment_start(self):
        g = make_graph(DEMO_EDGES)
        segs = self.registered_stack(g, DEMO_PATH, 3)
        assert segs[0].kind == NODE
        g.set_cost("C", "D", 3)  # A-B-C-D now 5, detour A-E-D is 4
        outcome = revalidate(g, DEMO_PATH, segs, 3)
        assert outcome.status == "at_risk"
        dev = outcome.deviation
        assert dev.segment_index == 0
        assert dev.hop_index == 0
        assert dev.from_node == "A"
        assert dev.expected_next == "B"
        assert dev.alternative_next == "E"
        # Alternative under new costs: 2 labels covering the whole line.
        alt = outcome.alternative
        assert alt.feasible
        assert alt.label_count == 2
        assert [s.kind for s in alt.segments] == [NODE, NODE]
        hops = [h for s in alt.segments for h in s.hops[:-1]] + [DEMO_PATH[-1]]
        assert hops == DEMO_PATH

    def test_earliest_deviation_mid_segment(self):
        edges = DEMO_EDGES + [("B", "F", 1), ("F", "D", 5)]
        g = make_graph(edges)
        segs = self.registered_stack(g, DEMO_PATH, 3)
        g.set_cost("F", "D", 1)  # B-F-D now ties B-C-D at cost 2
        outcome = revalidate(g, DEMO_PATH, segs, 3)
        assert outcome.status == "at_risk"
        dev = outcome.deviation
        assert dev.hop_index == 1
        assert dev.from_node == "B"
        assert dev.expected_next == "C"
        assert dev.alternative_next == "F"

    def test_no_alternative_when_limit_too_small(self):
        g = make_graph(DEMO_EDGES)
        segs = self.registered_stack(g, DEMO_PATH, 3)
        g.set_cost("C", "D", 3)
        outcome = revalidate(g, DEMO_PATH, segs, 1)
        assert outcome.status == "at_risk"
        assert not outcome.alternative.feasible
        assert outcome.alternative.min_labels_required == 2

    def test_adjacency_segment_never_deviates(self):
        g = make_graph(DEMO_EDGES)
        segs = [
            Segment(ADJACENCY, "A", "B", ["A", "B"]),
            Segment(ADJACENCY, "B", "C", ["B", "C"]),
            Segment(ADJACENCY, "C", "D", ["C", "D"]),
        ]
        validate_stack(g, DEMO_PATH, segs, 3)
        g.set_cost("C", "D", 100)  # pinned link, still followed exactly
        outcome = revalidate(g, DEMO_PATH, segs, 3)
        assert outcome.status == "valid"


class TestDeviationScan:
    def test_unreachable_target(self):
        g = make_graph([("A", "B", 1), ("B", "C", 1), ("C", "D", 1)])
        prefix = path_prefix_costs(g, DEMO_PATH)
        # Remove reachability by re-pointing: build graph without C->D.
        g2 = make_graph([("A", "B", 1), ("B", "C", 1), ("D", "E", 1)])
        dev = find_earliest_deviation(g2, DEMO_PATH, prefix, 0, 3, 0)
        assert dev.hop_index == 0
        assert "unreachable" in dev.reason

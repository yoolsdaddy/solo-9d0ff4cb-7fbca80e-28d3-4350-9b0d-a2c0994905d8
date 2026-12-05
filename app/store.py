"""In-memory storage for topologies and their registered segment stacks.

This is an offline planning tool, so state lives in process memory.  The
original registration is never mutated: re-pricing creates a new topology
version and revalidation only appends audit history entries.

Version consistency model
-------------------------
A topology is a sequence of *complete* cost versions.  Every cost-update
batch is validated in full against the current version on a private copy of
the graph; only when every update is valid is the new graph published and
the version bumped exactly once.  A failed batch leaves both the costs and
the version untouched.

Published ``Graph`` instances are never mutated afterwards (re-pricing
always publishes a fresh copy), so a request that pins a
``(version, graph)`` pair — topology read, planning or revalidation —
computes its single result from one complete version even while update
batches are committing concurrently.  A registration is validated and
bound to its version inside the same critical section, so the version
recorded on a registration (and on every revalidation history entry) is
always the version whose costs were actually used.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from typing import Optional

from .sr import Graph, Segment, validate_stack


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


class Store:
    def __init__(self) -> None:
        # One lock guards the topology records, version publication and
        # registration/history mutation.  Readers pin an immutable snapshot
        # under this lock and may then compute without holding it.
        self._lock = threading.Lock()
        self._topologies: dict[str, dict] = {}

    def reset(self) -> None:
        with self._lock:
            self._topologies.clear()

    # -- topologies -----------------------------------------------------
    def create_topology(self, name: str, graph: Graph) -> dict:
        with self._lock:
            rec = {
                "id": _new_id(),
                "name": name,
                # The supplied graph is the published version 1 and is never
                # mutated in place afterwards.
                "graph": graph,
                "version": 1,
                "created_at": _now(),
                "registrations": {},
                # version number -> immutable graph snapshot, retained for
                # audit and for reproducing any past version.
                "graph_versions": {1: graph},
            }
            self._topologies[rec["id"]] = rec
            return rec

    def get_topology(self, topology_id: str) -> Optional[dict]:
        """Return the live topology record (prefer :meth:`snapshot` for
        computations that must belong to one complete version)."""
        return self._topologies.get(topology_id)

    def snapshot(self, topo: dict) -> tuple[int, Graph]:
        """Atomically pin the currently published ``(version, graph)`` pair.

        The returned graph is immutable for its lifetime, so callers can run
        planning/revalidation against it without racing concurrent
        re-pricing batches.
        """
        with self._lock:
            return topo["version"], topo["graph"]

    def version_graph(self, topo: dict, version: int) -> Optional[Graph]:
        """Return the immutable graph published at ``version`` (if retained)."""
        with self._lock:
            return topo.get("graph_versions", {}).get(version)

    def apply_cost_updates(
        self, topo: dict, updates: list[tuple[str, str, int]]
    ) -> int:
        """Apply a whole re-pricing batch atomically.

        Every update is first applied to a private copy of the current
        graph (this validates positive costs and existing links).  If any
        update is invalid the exception propagates and nothing is
        published: the current costs and version are preserved.  On full
        success the copy becomes the new current version and the version
        number is bumped exactly once.
        """
        with self._lock:
            old_version = topo["version"]
            candidate = topo["graph"].copy()
            # Validation + mutation happen only on the private candidate.
            for source, target, cost in updates:
                candidate.set_cost(source, target, cost)

            new_version = old_version + 1
            # Single publication point: readers pinning under the lock see
            # either the old complete version or the new complete version,
            # never a half-applied batch.
            topo["graph"] = candidate
            topo["version"] = new_version
            topo["graph_versions"][new_version] = candidate
            return new_version

    # -- registrations ----------------------------------------------------
    def create_registration(
        self, topo: dict, path: list[str], label_limit: int, segments: list[Segment]
    ) -> dict:
        """Validate ``segments`` against the current complete version and
        persist the registration bound to that same version.

        Validation, version capture and insertion happen in one critical
        section, so a concurrent re-pricing batch can never leave a stack
        validated against old costs labelled with the new version.  Raises
        ``GraphError`` when the stack does not apply to the current
        topology; in that case no registration is stored.
        """
        with self._lock:
            version = topo["version"]
            graph = topo["graph"]
            validate_stack(graph, path, segments, label_limit)
            reg = {
                "id": _new_id(),
                "topology_id": topo["id"],
                "path": list(path),
                "label_limit": label_limit,
                "segments": [s.to_dict() for s in segments],
                "topology_version": version,
                "created_at": _now(),
                "history": [],
            }
            topo["registrations"][reg["id"]] = reg
            return reg

    def get_registration(self, topo: dict, registration_id: str) -> Optional[dict]:
        with self._lock:
            return topo["registrations"].get(registration_id)

    def list_registrations(self, topo: dict) -> list[dict]:
        with self._lock:
            # Snapshot the values under the lock so a concurrent insertion
            # cannot make the view iterator see a resized dict.
            return list(topo["registrations"].values())

    def append_history(self, reg: dict, entry: dict) -> None:
        with self._lock:
            reg["history"].append(entry)

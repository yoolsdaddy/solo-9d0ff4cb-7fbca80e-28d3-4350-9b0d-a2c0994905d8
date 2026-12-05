"""In-memory storage for topologies and their registered segment stacks.

This is an offline planning tool, so state lives in process memory.  The
original registration is never mutated: re-pricing creates a new topology
version and revalidation only appends audit history entries.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from typing import Optional

from .sr import Graph, Segment


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


class Store:
    def __init__(self) -> None:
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
                "graph": graph,
                "version": 1,
                "created_at": _now(),
                "registrations": {},
            }
            self._topologies[rec["id"]] = rec
            return rec

    def get_topology(self, topology_id: str) -> Optional[dict]:
        return self._topologies.get(topology_id)

    def apply_cost_updates(self, topo: dict, updates: list[tuple[str, str, int]]) -> int:
        """Apply new link costs; bumps the topology version."""
        with self._lock:
            for source, target, cost in updates:
                topo["graph"].set_cost(source, target, cost)
            topo["version"] += 1
            return topo["version"]

    # -- registrations ----------------------------------------------------
    def create_registration(
        self, topo: dict, path: list[str], label_limit: int, segments: list[Segment]
    ) -> dict:
        with self._lock:
            reg = {
                "id": _new_id(),
                "topology_id": topo["id"],
                "path": list(path),
                "label_limit": label_limit,
                "segments": [s.to_dict() for s in segments],
                "topology_version": topo["version"],
                "created_at": _now(),
                "history": [],
            }
            topo["registrations"][reg["id"]] = reg
            return reg

    def get_registration(self, topo: dict, registration_id: str) -> Optional[dict]:
        return topo["registrations"].get(registration_id)

    def list_registrations(self, topo: dict) -> list[dict]:
        return list(topo["registrations"].values())

    def append_history(self, reg: dict, entry: dict) -> None:
        with self._lock:
            reg["history"].append(entry)

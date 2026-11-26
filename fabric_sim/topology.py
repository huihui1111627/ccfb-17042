from __future__ import annotations

import math
import random
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple


TOPOLOGY_PRESETS: Dict[str, Dict[str, Any]] = {
    "demo": {
        "access_count": 6,
        "agg_count": 4,
        "core_count": 2,
        "hosts_per_access": 4,
        "uplinks_per_access": 2,
    },
    "small": {
        "access_count": 24,
        "agg_count": 8,
        "core_count": 4,
        "hosts_per_access": 8,
        "uplinks_per_access": 4,
    },
    "medium": {
        "access_count": 48,
        "agg_count": 12,
        "core_count": 8,
        "hosts_per_access": 8,
        "uplinks_per_access": 4,
    },
    "large": {
        "access_count": 120,
        "agg_count": 20,
        "core_count": 10,
        "hosts_per_access": 8,
        "uplinks_per_access": 4,
    },
    "xlarge": {
        "access_count": 256,
        "agg_count": 32,
        "core_count": 16,
        "hosts_per_access": 8,
        "uplinks_per_access": 4,
    },
}


@dataclass
class TopologyConfig:
    preset: str = "medium"
    seed: int = 42
    # Optional explicit counts override the named preset.
    access_count: Optional[int] = None
    agg_count: Optional[int] = None
    core_count: Optional[int] = None
    hosts_per_access: Optional[int] = None
    uplinks_per_access: Optional[int] = None
    # 0 = symmetric Clos; 0.15 = mild missing links/capacity skew;
    # 0.35 = pronounced asymmetry.
    asymmetry: float = 0.0
    capacity_skew: Optional[float] = None
    jitter_us: float = 5.0
    name: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "TopologyConfig":
        data = dict(data or {})
        if "size" in data and "preset" not in data:
            data["preset"] = data.pop("size")
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Node:
    id: int
    name: str
    tier: int
    role: str
    x: float
    y: float
    kind: str = "switch"
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Link:
    id: str
    index: int
    a: int
    b: int
    capacity_gbps: float
    kind: str = "fabric"
    delay_us: float = 0.5
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Host:
    id: str
    ip: str
    access_id: int
    index_in_rack: int
    nic_gbps: float = 10.0
    metadata: Dict[str, Any] = field(default_factory=dict)


class Topology:
    def __init__(
        self,
        config: TopologyConfig,
        nodes: List[Node],
        links: List[Link],
        hosts: List[Host],
    ):
        self.config = config
        self.nodes = nodes
        self.links = links
        self.hosts = hosts
        self.node_by_id = {n.id: n for n in nodes}
        self.host_by_id = {h.id: h for h in hosts}
        self.adjacency: Dict[int, List[Tuple[int, int]]] = {n.id: [] for n in nodes}
        self.fabric_adj: Dict[int, List[Tuple[int, int]]] = {
            n.id: [] for n in nodes if n.kind == "switch"
        }
        for link in links:
            self.adjacency.setdefault(link.a, []).append((link.b, link.index))
            self.adjacency.setdefault(link.b, []).append((link.a, link.index))
            if link.kind == "fabric":
                self.fabric_adj.setdefault(link.a, []).append((link.b, link.index))
                self.fabric_adj.setdefault(link.b, []).append((link.a, link.index))

    @property
    def switch_count(self) -> int:
        return sum(1 for n in self.nodes if n.kind == "switch")

    @property
    def fabric_links(self) -> List[Link]:
        return [lk for lk in self.links if lk.kind == "fabric"]

    def tier_nodes(self, tier: int) -> List[Node]:
        return [n for n in self.nodes if n.kind == "switch" and n.tier == tier]

    def bfs_distances(self, dst_id: int) -> List[int]:
        """Unweighted hop distances over switch fabric links."""
        n = len(self.nodes)
        dist = [-1] * n
        if dst_id < 0 or dst_id >= n:
            return dist
        dist[dst_id] = 0
        queue = [dst_id]
        head = 0
        while head < len(queue):
            u = queue[head]
            head += 1
            for v, _link_idx in self.fabric_adj.get(u, []):
                if dist[v] < 0:
                    dist[v] = dist[u] + 1
                    queue.append(v)
        return dist

    def ecmp_group(
        self, node_id: int, dst_id: int, distances: Optional[List[int]] = None
    ) -> List[Tuple[int, int]]:
        """Equal-cost next hops toward dst_id.

        Returns ``(next_node_id, link_index)`` pairs sorted by next-node id so
        hash member ordering is deterministic.
        """
        if node_id == dst_id:
            return []
        dist = distances if distances is not None else self.bfs_distances(dst_id)
        if dist[node_id] <= 0:
            return []
        group: List[Tuple[int, int]] = []
        for next_id, link_idx in self.fabric_adj.get(node_id, []):
            if dist[next_id] == dist[node_id] - 1:
                group.append((next_id, link_idx))
        group.sort(key=lambda item: (item[0], item[1]))
        return group

    def to_dict(self, include_hosts: bool = False) -> Dict[str, Any]:
        cfg = self.config
        return {
            "config": asdict(cfg),
            "switch_count": self.switch_count,
            "host_count": len(self.hosts),
            "nodes": [asdict(n) for n in self.nodes if n.kind == "switch"],
            "links": [
                asdict(lk)
                for lk in self.links
                if lk.kind == "fabric"
            ],
            "hosts": [asdict(h) for h in self.hosts] if include_hosts else [],
            "presets": TOPOLOGY_PRESETS,
        }


def _layout_positions(count: int, width: float, y: float, margin: float = 50.0):
    if count <= 1:
        return [width / 2]
    usable = width - 2 * margin
    return [margin + usable * i / (count - 1) for i in range(count)]


def generate_topology(config: Optional[TopologyConfig | Dict[str, Any]] = None) -> Topology:
    if config is None:
        config = TopologyConfig()
    elif isinstance(config, dict):
        config = TopologyConfig.from_dict(config)

    preset = TOPOLOGY_PRESETS.get(config.preset, TOPOLOGY_PRESETS["medium"])
    access_n = int(config.access_count or preset["access_count"])
    agg_n = int(config.agg_count or preset["agg_count"])
    core_n = int(config.core_count or preset["core_count"])
    hosts_per_access = int(
        config.hosts_per_access or preset["hosts_per_access"]
    )
    uplinks = int(config.uplinks_per_access or preset["uplinks_per_access"])
    uplinks = max(1, min(uplinks, agg_n))
    asym = max(0.0, min(1.0, float(config.asymmetry or 0.0)))
    capacity_skew = asym if config.capacity_skew is None else float(config.capacity_skew)

    rng = random.Random(config.seed)
    width = 1280.0
    ys = {2: 70.0, 1: 310.0, 0: 570.0}
    core_x = _layout_positions(core_n, width, ys[2])
    agg_x = _layout_positions(agg_n, width, ys[1])
    access_x = _layout_positions(access_n, width, ys[0])

    nodes: List[Node] = []
    # IDs are tier-block ordered: core, agg, access is less intuitive for API.
    # Use access=0..A-1, agg=A..A+G-1, core=A+G.. .
    access_ids = list(range(access_n))
    agg_ids = list(range(access_n, access_n + agg_n))
    core_ids = list(range(access_n + agg_n, access_n + agg_n + core_n))

    for i, node_id in enumerate(access_ids):
        nodes.append(
            Node(node_id, f"ACC-{i+1:03d}", 0, "access", access_x[i], ys[0])
        )
    for i, node_id in enumerate(agg_ids):
        nodes.append(Node(node_id, f"AGG-{i+1:02d}", 1, "aggregation", agg_x[i], ys[1]))
    for i, node_id in enumerate(core_ids):
        nodes.append(Node(node_id, f"CORE-{i+1:02d}", 2, "core", core_x[i], ys[2]))

    links: List[Link] = []
    link_index = 0

    def add_link(a: int, b: int, capacity: float, kind: str = "fabric") -> Link:
        nonlocal link_index
        jitter = rng.random() * max(0.0, config.jitter_us)
        link = Link(
            id=f"L{link_index}",
            index=link_index,
            a=a,
            b=b,
            capacity_gbps=float(capacity),
            kind=kind,
            delay_us=round(0.3 + jitter, 3),
            metadata={},
        )
        links.append(link)
        link_index += 1
        return link

    # Access -> aggregation.  Spread uplinks in a deterministic block/cyclic
    # pattern.  Symmetric mode gives every access the same uplink count.
    for ai, aid in enumerate(access_ids):
        count = uplinks
        if asym > 0 and rng.random() < asym:
            count = max(2, count - rng.randint(1, min(2, count - 1)))
        # Evenly spread selected aggregation switches across the agg tier.
        if count >= agg_n:
            chosen = list(range(agg_n))
        else:
            # Rotate an evenly spaced pattern.  Using ai (not ai*step) as the
            # rotation keeps aggregation degrees balanced for standard presets.
            start = ai % agg_n
            chosen = sorted(
                {(start + int(round(k * agg_n / count))) % agg_n for k in range(count)}
            )
            while len(chosen) < count:
                candidate = rng.randrange(agg_n)
                if candidate not in chosen:
                    chosen.append(candidate)
            chosen.sort()
        for gi in chosen:
            cap = 100.0
            if capacity_skew > 0 and rng.random() < capacity_skew * 0.5:
                cap = rng.choice([10.0, 25.0, 40.0, 200.0])
            add_link(aid, agg_ids[gi], cap)

    # Aggregation -> core full mesh, with optional controlled missing links.
    for gid in agg_ids:
        for ci, cid in enumerate(core_ids):
            remove = asym > 0 and rng.random() < asym * 0.35
            # Never remove so many that a node loses all uplinks.
            degree = sum(1 for lk in links if lk.kind == "fabric" and (lk.a == gid or lk.b == gid))
            if remove and degree <= 2:
                remove = False
            if not remove:
                cap = 100.0
                if capacity_skew > 0 and rng.random() < capacity_skew * 0.35:
                    cap = rng.choice([40.0, 100.0, 200.0, 400.0])
                add_link(gid, cid, cap)

    # Hosts and access links.
    hosts: List[Host] = []
    host_idx = 0
    for ai, aid in enumerate(access_ids):
        for rack_h in range(hosts_per_access):
            hid = f"H{host_idx+1:05d}"
            ip = f"10.{(ai // 254) % 256}.{ai % 254 + 1}.{rack_h + 2}"
            nic = float(rng.choice([1.0, 10.0, 10.0, 25.0]))
            # Elephants are usually on 10/25 Gb NICs; keep host link metadata.
            hosts.append(Host(hid, ip, aid, rack_h, nic))
            add_link(aid, -host_idx - 1, nic, kind="host")
            host_idx += 1

    topo = Topology(config, nodes, links, hosts)

    # Safety check: every switch should reach every access switch.  The
    # controlled random removal is conservative, but assert during generation.
    for aid in access_ids[: min(len(access_ids), 8)]:
        dist = topo.bfs_distances(aid)
        for n in nodes:
            if n.kind == "switch":
                assert dist[n.id] >= 0, f"topology partition at {n.id}"
    return topo

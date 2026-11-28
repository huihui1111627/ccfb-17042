"""3 层 folded-Clos（edge/agg/core）拓扑构造与最短路下一跳计算。

布线规则（规则化、可复现）：
  edge i 的第 j 条上行连到 agg  (i*edge_up + j) % n_agg
  agg  a 的第 k 条上行连到 core (a*agg_up + k) % n_core
要求 n_edge*edge_up 能被 n_agg 整除、n_agg*agg_up 能被 n_core 整除，
这样每台 agg 的下联度、每台 core 的下联度均匀（拓扑本身对称）。
"""
from __future__ import annotations

LAYER_ORDER = {"edge": 0, "agg": 1, "core": 2}


class Topology:
    def __init__(self, name, capacity_gbps, switches, neighbors, hosts):
        self.name = name
        self.capacity_gbps = float(capacity_gbps)
        self.switches = switches      # id -> {"layer": str, "index": int}
        self.neighbors = neighbors    # id -> [nbr id, ...]  列表下标即端口号
        self.hosts = hosts            # edge id -> [ip, ...]
        self.layer_of = {s: info["layer"] for s, info in switches.items()}
        self.port_index = {s: {n: i for i, n in enumerate(ns)}
                           for s, ns in neighbors.items()}
        # 无向链路（排序后的二元组），用于展示和遍历
        seen, self.links = set(), []
        for a, ns in neighbors.items():
            for b in ns:
                k = (a, b) if a < b else (b, a)
                if k not in seen:
                    seen.add(k)
                    self.links.append(k)
        self.edges = sorted([s for s in switches if self.layer_of[s] == "edge"],
                            key=lambda s: switches[s]["index"])
        self.aggs = sorted([s for s in switches if self.layer_of[s] == "agg"],
                           key=lambda s: switches[s]["index"])
        self.cores = sorted([s for s in switches if self.layer_of[s] == "core"],
                            key=lambda s: switches[s]["index"])
        # agg 直连的 edge 集合（core 选下行用）
        self.agg_edges = {a: {n for n in neighbors[a] if self.layer_of[n] == "edge"}
                          for a in self.aggs}
        self._nh_cache = {}

    # ---- 基本查询 ----
    def port_of(self, sw, nbr):
        return self.port_index[sw][nbr]

    def n_ports(self, sw):
        return len(self.neighbors[sw])

    def uplink_ports(self, sw):
        """指向上一层的 (port, nbr) 列表。core 没有上行。"""
        layer = self.layer_of[sw]
        if layer == "core":
            return []
        up = "agg" if layer == "edge" else "core"
        return [(i, n) for i, n in enumerate(self.neighbors[sw])
                if self.layer_of[n] == up]

    # ---- 路由 ----
    def next_hops(self, sw, dst_edge):
        """去往 dst_edge 的等价下一跳 [(port, nbr), ...]（最短路、ECMP 组）。"""
        key = (sw, dst_edge)
        r = self._nh_cache.get(key)
        if r is not None:
            return r
        layer = self.layer_of[sw]
        if layer == "edge":
            out = [] if sw == dst_edge else \
                [(i, n) for i, n in enumerate(self.neighbors[sw])]
        elif layer == "agg":
            down = None
            for i, n in enumerate(self.neighbors[sw]):
                if n == dst_edge:
                    down = [(i, n)]
                    break
            out = down if down else \
                [(i, n) for i, n in enumerate(self.neighbors[sw])
                 if self.layer_of[n] == "core"]
        else:  # core：下行到任意一台直连 dst_edge 的 agg，等价多路径
            out = [(i, n) for i, n in enumerate(self.neighbors[sw])
                   if dst_edge in self.agg_edges[n]]
        self._nh_cache[key] = out
        return out

    def boundary_of(self, a, b):
        return "%s->%s" % (self.layer_of[a], self.layer_of[b])


def folded_clos(name, n_edge, n_agg, n_core, edge_up, agg_up,
                hosts_per_edge=8, capacity_gbps=100.0):
    if edge_up > n_agg or agg_up > n_core:
        raise ValueError("uplinks exceed switches in upper layer")
    if (n_edge * edge_up) % n_agg or (n_agg * agg_up) % n_core:
        raise ValueError("非规则布线：度数不能均分，拓扑会天然不对称")
    switches, neighbors, hosts = {}, {}, {}

    def add(kind, idx):
        sid = "%s%d" % (kind[0].upper(), idx)
        switches[sid] = {"layer": kind, "index": idx}
        neighbors[sid] = []
        return sid

    edges = [add("edge", i) for i in range(n_edge)]
    aggs = [add("agg", i) for i in range(n_agg)]
    cores = [add("core", i) for i in range(n_core)]

    def link(a, b):
        neighbors[a].append(b)
        neighbors[b].append(a)

    for i, e in enumerate(edges):
        for j in range(edge_up):
            link(e, aggs[(i * edge_up + j) % n_agg])
    for a, ag in enumerate(aggs):
        for k in range(agg_up):
            link(ag, cores[(a * agg_up + k) % n_core])
    for i, e in enumerate(edges):
        hosts[e] = ["10.%d.%d.%d" % (i // 256, i % 256, h + 1)
                    for h in range(hosts_per_edge)]
    return Topology(name, capacity_gbps, switches, neighbors, hosts)


# 几种规模的预设拓扑
PRESETS = {
    # 12 台交换机：edge 上行 2，agg 上行 2
    "small": dict(name="small", n_edge=8, n_agg=4, n_core=2,
                  edge_up=2, agg_up=2, hosts_per_edge=8),
    # 56 台交换机：edge 上行 4，agg 上行 4
    "medium": dict(name="medium", n_edge=32, n_agg=16, n_core=8,
                   edge_up=4, agg_up=4, hosts_per_edge=8),
    # 208 台交换机：edge 上行 4，agg 上行 4
    "large": dict(name="large", n_edge=128, n_agg=64, n_core=16,
                  edge_up=4, agg_up=4, hosts_per_edge=8),
    # 336 台交换机：edge 上行 8，agg 上行 4
    "xl": dict(name="xl", n_edge=256, n_agg=64, n_core=16,
               edge_up=8, agg_up=4, hosts_per_edge=4),
}

DEFAULT_FLOWS = {"small": 20000, "medium": 60000, "large": 120000, "xl": 150000}


def build_topo(spec):
    """spec：预设名，或 'n_edge,n_agg,n_core,edge_up,agg_up[,hosts_per_edge]'。"""
    if spec in PRESETS:
        return folded_clos(**PRESETS[spec])
    parts = [int(x) for x in spec.split(",")]
    if len(parts) not in (5, 6):
        raise ValueError("自定义拓扑格式: n_edge,n_agg,n_core,edge_up,agg_up[,hosts]")
    return folded_clos("custom-" + spec, *parts)

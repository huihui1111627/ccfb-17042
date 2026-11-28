"""流量生成：真实五元组 + 流大小分布，三种画像。

  mice         大量小流（lognormal，中位数 ~60KB），源宿均匀随机
  elephant     少数大流（0.2%，10MB~2GB 对数均匀）+ 大量小流
  concentrated 大量小流，但 80% 集中到少数几个目的地址（如 VIP/存储）
"""
from __future__ import annotations

import math
import random
from collections import namedtuple

Flow = namedtuple("Flow", ["src_ip", "dst_ip", "src_port", "dst_port",
                           "proto", "size", "src_edge", "dst_edge"])

PROFILES = ("mice", "elephant", "concentrated")

_SERVICE_PORTS = [80, 443, 8080, 3306, 6379, 9000, 11211]


def _mice_size(rng):
    return max(1_000, min(3_000_000,
                          int(rng.lognormvariate(math.log(60_000), 1.2))))


def gen_flows(topo, profile, n_flows, seed=1):
    if profile not in PROFILES:
        raise ValueError("未知画像: %s" % profile)
    rng = random.Random(seed)
    edges = topo.edges
    host_of = {e: topo.hosts[e] for e in edges}
    all_hosts = [(e, ip) for e in edges for ip in host_of[e]]
    # 集中式画像的热点目的地址（约 6 个 VIP）
    hot = rng.sample(all_hosts, min(6, len(all_hosts)))

    flows = []
    for _ in range(n_flows):
        se = rng.choice(edges)
        de = rng.choice(edges)
        while de == se:
            de = rng.choice(edges)
        src = rng.choice(host_of[se])
        if profile == "concentrated" and rng.random() < 0.8:
            de, dst = hot[rng.randrange(len(hot))]
        else:
            dst = rng.choice(host_of[de])
        if profile == "elephant" and rng.random() < 0.002:
            size = int(10 ** rng.uniform(7.0, 9.3))   # 10MB ~ 2GB
        else:
            size = _mice_size(rng)
        flows.append(Flow(src, dst,
                          rng.randint(1024, 65535), rng.choice(_SERVICE_PORTS),
                          "tcp", size, se, de))
    return flows


def flow_summary(flows):
    sizes = sorted(f.size for f in flows)
    total = sum(sizes)
    out = {"n_flows": len(flows), "total_bytes": total,
           "p50": sizes[len(sizes) // 2],
           "p99": sizes[int(len(sizes) * 0.99)],
           "max": sizes[-1]}
    top1 = sum(sizes[int(len(sizes) * 0.99):])
    out["top1pct_byte_share"] = round(top1 / total, 4)
    return out

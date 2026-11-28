"""逐跳转发模拟。

每条流（或每个 flowlet）从源 edge 出发，沿途每台交换机：
  1. 算去往目的 edge 的等价下一跳组（最短路 ECMP）
  2. 只有 1 个下一跳 → 直接转发
     多个 → 按该交换机的 HashConfig 选口；
            若开启大流调度且该流超过阈值 → 选当前累计字节最少的口（贪心）
            若开启 flowlet → 每个 flowlet 用不同的 salt 重新哈希
记录：每条有向链路字节数、每台交换机每端口字节数、
      每端口的上游来源（上游交换机:上游出口 -> 字节数，供极化分析和页面下钻）。

乱序模型（仅 flowlet 场景）：链路时延 = 传播 2us + 利用率*200us 排队；
流内相邻 flowlet 若走了不同时延的路径，后发先至即产生乱序，
乱序报文数按该 flowlet 的全部报文估计（MTU 1500）。
"""
from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import dataclass

from .hashing import flow_key_bytes

MEAN_UTIL_TARGET = 0.5      # 用全网平均利用率 50% 反推模拟时长
PROP_DELAY_S = 2e-6         # 每跳传播时延
QUEUE_DELAY_S = 2e-4        # 满载时的排队时延
FLOW_RATE_Bps = 10e9 / 8    # 单流发送速率 10Gbps
MTU = 1500
MAX_FLOWLETS = 4000
BIG_FLOW_BYTES = 1_000_000  # 统计“大流占比”用的阈值


@dataclass
class SimOptions:
    cfg_for: object = None          # (sw_id) -> HashConfig
    elephant_threshold: float = None   # 大流单独调度阈值（字节）
    flowlet_size: float = None         # flowlet 平均字节数，None 表示不启用
    flowlet_mode: str = "load"         # load: 选当前最空闲口（CONGA 式）；
                                       # hash: 每个 flowlet 加盐重哈希
    seed: int = 0


class SimResult:
    def __init__(self, topo, opts):
        self.topo = topo
        self.opts = opts
        self.link_bytes = defaultdict(int)        # (a,b) 有向
        self.link_big_bytes = defaultdict(int)    # 其中大流(>=1MB)贡献
        self.port_bytes = {s: [0] * topo.n_ports(s) for s in topo.switches}
        self.provenance = {s: defaultdict(lambda: defaultdict(int))
                           for s in topo.switches}   # sw -> port -> (up_sw,up_port)|None -> bytes
        self.flowlet_paths = []                   # flowlet 场景的每流路径
        self.n_flows = 0
        self.total_bytes = 0
        self.duration_s = 0.0
        self.reorder_pkts = 0
        self.total_pkts = 0

    # ---- 派生量 ----
    def utilization(self):
        cap = self.topo.capacity_gbps * 1e9 / 8 * self.duration_s
        return {l: b / cap for l, b in self.link_bytes.items()}

    def link_latency(self):
        return {l: PROP_DELAY_S + min(u, 1.5) * QUEUE_DELAY_S
                for l, u in self.utilization().items()}


def _split_flowlets(size, mean, rng):
    chunks, rem, i = [], size, 0
    while rem > 0 and i < MAX_FLOWLETS:
        c = min(rem, mean * rng.uniform(0.5, 1.5))
        chunks.append((c, i))
        rem -= c
        i += 1
    if rem > 0:
        chunks.append((rem, i))
    return chunks


def run_sim(topo, flows, opts):
    res = SimResult(topo, opts)
    rng = random.Random(opts.seed ^ 0x5EED)
    key_cache = {}
    port_load = {s: [0] * topo.n_ports(s) for s in topo.switches}
    use_flowlet = opts.flowlet_size is not None

    for f in flows:
        res.n_flows += 1
        res.total_bytes += f.size
        big = f.size >= BIG_FLOW_BYTES
        chunks = _split_flowlets(f.size, opts.flowlet_size, rng) \
            if use_flowlet else [(f.size, 0)]
        fpaths = [] if use_flowlet else None
        for csize, salt in chunks:
            sw, prev = f.src_edge, None
            path = [] if use_flowlet else None
            while sw != f.dst_edge:
                nh = topo.next_hops(sw, f.dst_edge)
                if len(nh) == 1:
                    port, nbr = nh[0]
                else:
                    cfg = opts.cfg_for(sw)
                    elephant = opts.elephant_threshold and \
                        f.size >= opts.elephant_threshold
                    flowlet_lb = use_flowlet and opts.flowlet_mode == "load"
                    if elephant or flowlet_lb:
                        # 贪心选当前累计字节最少的口（大流调度 / flowlet 负载感知）
                        loads = port_load[sw]
                        idx = min(range(len(nh)), key=lambda i: loads[nh[i][0]])
                    else:
                        k = (id(f), cfg.fields)
                        kb = key_cache.get(k)
                        if kb is None:
                            kb = flow_key_bytes(f, cfg.fields)
                            key_cache[k] = kb
                        idx = cfg.pick(kb, len(nh), salt)
                    port, nbr = nh[idx]
                link = (sw, nbr)
                res.link_bytes[link] += csize
                if big:
                    res.link_big_bytes[link] += csize
                res.port_bytes[sw][port] += csize
                port_load[sw][port] += csize
                res.provenance[sw][port][prev] += csize
                if path is not None:
                    path.append(link)
                prev = (sw, port)
                sw = nbr
            if use_flowlet:
                fpaths.append((csize, path))
        if use_flowlet:
            res.flowlet_paths.append(fpaths)

    # 模拟时长：令全网有向链路平均利用率为 MEAN_UTIL_TARGET
    n_dir_links = 2 * len(topo.links)
    cap_Bps = topo.capacity_gbps * 1e9 / 8
    total_on_wire = sum(res.link_bytes.values())
    res.duration_s = total_on_wire / (MEAN_UTIL_TARGET * n_dir_links * cap_Bps)

    if use_flowlet:
        _count_reorders(res)
    return res


def _count_reorders(res):
    lat = res.link_latency()
    for fpaths in res.flowlet_paths:
        t_send, max_arr = 0.0, -1.0
        for csize, path in fpaths:
            arr = t_send + sum(lat[l] for l in path)
            pkts = csize / MTU
            if arr < max_arr - 1e-12:
                res.reorder_pkts += pkts
            else:
                max_arr = arr
            t_send += csize / FLOW_RATE_Bps
            res.total_pkts += pkts

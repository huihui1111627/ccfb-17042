"""哈希配置推荐：对给定拓扑+流量，真跑转发评估候选配置，输出每层推荐。

评分 = 最差边界的 (max/mean 利用率) + 4 * 乱序报文占比
（乱序是要付出代价的，flowlet 类方案用它参与权衡）。
"""
from __future__ import annotations

from .analysis import boundary_stats, worst_ratio
from .hashing import ALL_FIELDS, HashConfig
from .mitigate import LEVEL_FIELDS, LEVEL_SEEDS
from .sim import SimOptions, run_sim

REORDER_PENALTY = 4.0


def _score(res, bstats):
    worst = worst_ratio(bstats, ecmp_only=True)
    reorder = res.reorder_pkts / res.total_pkts if res.total_pkts else 0.0
    return worst + REORDER_PENALTY * reorder, worst, reorder


def _eval(topo, flows, name, opts):
    res = run_sim(topo, flows, opts)
    bs = boundary_stats(topo, res)
    score, worst, reorder = _score(res, bs)
    return {"name": name, "score": round(score, 4),
            "worst_ratio": round(worst, 4),
            "reorder_ratio": round(reorder, 6),
            "opts": opts, "res": res, "bstats": bs}


def recommend(topo, flows, log=print):
    layer = topo.layer_of
    tried = []

    # 第一阶段：纯哈希配置
    def c_same(sw):
        return HashConfig()

    def c_level_seed(sw):
        return HashConfig(seed=LEVEL_SEEDS[layer[sw]])

    def c_switch_seed(sw):
        return HashConfig(seed=topo.switches[sw]["index"] * 7919
                          + LEVEL_SEEDS[layer[sw]])

    def c_fields(sw):
        return HashConfig(fields=LEVEL_FIELDS[layer[sw]],
                          seed=LEVEL_SEEDS[layer[sw]])

    def c_crc32(sw):
        return HashConfig(func="crc32", seed=LEVEL_SEEDS[layer[sw]])

    stage1 = [("同种子五元组(基线)", c_same),
              ("每层不同种子", c_level_seed),
              ("每台不同种子", c_switch_seed),
              ("每层不同字段+种子", c_fields),
              ("crc32+每层种子", c_crc32)]
    log("  [recommend] 阶段1：哈希配置 %d 个候选" % len(stage1))
    r1 = [_eval(topo, flows, n, SimOptions(cfg_for=f)) for n, f in stage1]
    tried += r1
    best1 = min(r1, key=lambda r: r["score"])

    # 第二阶段：在最好的哈希配置上叠加大流调度
    log("  [recommend] 阶段2：叠加大流调度")
    r2 = []
    for thr in (1_000_000, 10_000_000):
        r2.append(_eval(topo, flows, "%s+大流调度>=%dMB" % (best1["name"], thr // 1_000_000),
                        SimOptions(cfg_for=best1["opts"].cfg_for,
                                   elephant_threshold=thr)))
    tried += r2
    best2 = min([best1] + r2, key=lambda r: r["score"])

    # 第三阶段：flowlet（会带来乱序，评分里体现）
    log("  [recommend] 阶段3：flowlet 切换")
    r3 = []
    for fl in (64_000, 256_000):
        r3.append(_eval(topo, flows, "%s+flowlet(%dKB)" % (best2["name"], fl // 1000),
                        SimOptions(cfg_for=best2["opts"].cfg_for,
                                   elephant_threshold=best2["opts"].elephant_threshold,
                                   flowlet_size=fl)))
    tried += r3
    best = min([best2] + r3, key=lambda r: r["score"])

    # 汇总每台交换机的推荐配置（按层给出，含种子策略说明）
    opts = best["opts"]
    per_level = {}
    for lay in ("edge", "agg", "core"):
        sw = next(s for s in topo.switches if layer[s] == lay)
        cfg = opts.cfg_for(sw)
        per_level[lay] = {"func": cfg.func, "fields": list(cfg.fields),
                          "seed": cfg.seed, "method": cfg.method}
    return {
        "best_name": best["name"],
        "best_score": best["score"],
        "per_level_config": per_level,
        "elephant_threshold": opts.elephant_threshold,
        "flowlet_size": opts.flowlet_size,
        "worst_ratio": best["worst_ratio"],
        "reorder_ratio": best["reorder_ratio"],
        "candidates": [{"name": t["name"], "score": t["score"],
                        "worst_ratio": t["worst_ratio"],
                        "reorder_ratio": t["reorder_ratio"]} for t in tried],
    }

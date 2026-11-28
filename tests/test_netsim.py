"""冒烟测试：验证模拟器的核心物理结论。

运行：python3 tests/test_netsim.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from netsim import analysis
from netsim.mitigate import make_scenarios
from netsim.sim import SimOptions, run_sim
from netsim.topology import build_topo
from netsim.traffic import gen_flows


def test_polarization_and_fix():
    """同级同种子 crc16 必然极化；换字段组合后显著缓解。"""
    topo = build_topo("small")
    flows = gen_flows(topo, "mice", 8000, 3)
    scen = make_scenarios(topo)
    res_base = run_sim(topo, flows, scen["baseline"][1])
    res_fix = run_sim(topo, flows, scen["varied-fields"][1])
    polar = analysis.polarization(topo, res_base)
    assert polar["edge->agg"]["cramers_v"] > 0.9, polar
    bs_base = analysis.boundary_stats(topo, res_base)
    bs_fix = analysis.boundary_stats(topo, res_fix)
    w_base = analysis.worst_ratio(bs_base)
    w_fix = analysis.worst_ratio(bs_fix)
    assert w_base > 1.5 * w_fix, (w_base, w_fix)
    # 基线下应有完全空闲的 fabric 链路（极化的标志）
    assert any(s["n_idle"] > 0 for s in bs_base.values())
    print("ok: 极化复现 + 换字段缓解 (%.2f -> %.2f)" % (w_base, w_fix))


def test_topology_symmetric():
    """预设拓扑本身必须是对称的（否则归因基准就错了）。"""
    for preset in ("small", "medium", "large"):
        topo = build_topo(preset)
        asym = analysis.asymmetry(topo)
        assert asym["ratio"] <= 1.05, (preset, asym)
    print("ok: 三种预设拓扑对称性精确验证通过")


def test_elephant_attribution():
    """elephant 画像下，热链路应主要归因于大流。"""
    topo = build_topo("small")
    flows = gen_flows(topo, "elephant", 8000, 5)
    scen = make_scenarios(topo)
    res = run_sim(topo, flows, scen["baseline"][1])
    ele = analysis.elephant_attribution(topo, res)
    assert ele["hot_link_big_share"] > 0.5, ele
    print("ok: 大流归因 share=%.2f" % ele["hot_link_big_share"])


def test_flowlet_reorder():
    """flowlet 切换要付出乱序代价；负载感知选口应改善均衡。"""
    topo = build_topo("small")
    flows = gen_flows(topo, "elephant", 8000, 5)
    scen = make_scenarios(topo)
    base = run_sim(topo, flows, scen["baseline"][1])
    opts = SimOptions(cfg_for=scen["baseline"][1].cfg_for,
                      flowlet_size=32_000, flowlet_mode="load")
    res = run_sim(topo, flows, opts)
    assert res.total_pkts > 0 and res.reorder_pkts > 0
    w_base = analysis.worst_ratio(analysis.boundary_stats(topo, base))
    w_fl = analysis.worst_ratio(analysis.boundary_stats(topo, res))
    assert w_fl < w_base
    print("ok: flowlet 改善均衡 (%.2f -> %.2f)，乱序占比 %.3f" %
          (w_base, w_fl, res.reorder_pkts / res.total_pkts))


def test_crc_seed_linearity():
    """CRC 类哈希只换种子不能解极化（线性性 → 端口只是置换）。"""
    topo = build_topo("medium")
    flows = gen_flows(topo, "mice", 15000, 2)
    scen = make_scenarios(topo)
    w = {}
    for name in ("baseline", "level-seed", "varied-fields"):
        res = run_sim(topo, flows, scen[name][1])
        w[name] = analysis.worst_ratio(analysis.boundary_stats(topo, res))
    assert w["varied-fields"] < 0.75 * w["level-seed"], w
    print("ok: CRC 换种子=%.2f 远不如换字段=%.2f（基线 %.2f）" %
          (w["level-seed"], w["varied-fields"], w["baseline"]))


if __name__ == "__main__":
    test_polarization_and_fix()
    test_topology_symmetric()
    test_elephant_attribution()
    test_flowlet_reorder()
    test_crc_seed_linearity()
    print("全部通过")

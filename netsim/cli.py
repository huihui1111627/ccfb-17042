"""命令行入口：构造拓扑与流量 → 跑基线和各改法场景 → 归因分析 → 推荐配置 →
输出 results.json 和 report.html。

示例：
  python3 -m netsim --topo medium --profile elephant
  python3 -m netsim --topo 16,8,4,4,4 --profile concentrated --flows 40000
"""
from __future__ import annotations

import argparse
import json
import os
import time

from . import analysis
from .mitigate import make_scenarios
from .recommend import recommend
from .report import render_html
from .sim import run_sim
from .topology import DEFAULT_FLOWS, build_topo
from .traffic import PROFILES, flow_summary, gen_flows


def _export_scenario(topo, res, desc):
    util = res.utilization()
    # 页面用无向链路 id，取双向较大利用率
    udir = {}
    for (a, b), u in util.items():
        key = "%s|%s" % ((a, b) if a < b else (b, a))
        udir[key] = max(udir.get(key, 0.0), u)
    prov = {}
    for sw, ports in res.provenance.items():
        sp = {}
        for port, ups in ports.items():
            sp[str(port)] = {("src" if k is None else "%s:%d" % k): v
                             for k, v in ups.items()}
        prov[sw] = sp
    return {
        "desc": desc,
        "boundary": analysis.boundary_stats(topo, res),
        "reorder": ({"pkts": res.reorder_pkts, "total": res.total_pkts,
                     "ratio": res.reorder_pkts / res.total_pkts}
                    if res.total_pkts else None),
        "util": {k: round(v, 5) for k, v in udir.items()},
        "port_bytes": {s: v for s, v in res.port_bytes.items()},
        "prov": prov,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(prog="netsim")
    ap.add_argument("--topo", default="medium",
                    help="预设 small/medium/large/xl，或自定义 "
                         "'n_edge,n_agg,n_core,edge_up,agg_up[,hosts]'")
    ap.add_argument("--profile", default="elephant", choices=PROFILES)
    ap.add_argument("--flows", type=int, default=0, help="流数量（默认按拓扑规模）")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", default="out")
    ap.add_argument("--no-recommend", action="store_true")
    ap.add_argument("--scenarios", default="",
                    help="逗号分隔的场景子集，默认全部")
    args = ap.parse_args(argv)

    t0 = time.time()
    topo = build_topo(args.topo)
    preset = args.topo if args.topo in DEFAULT_FLOWS else "medium"
    n_flows = args.flows or DEFAULT_FLOWS[preset]
    print("[1/5] 拓扑 %s：%d 台交换机，%d 条链路" %
          (topo.name, len(topo.switches), len(topo.links)))
    flows = gen_flows(topo, args.profile, n_flows, args.seed)
    fstats = flow_summary(flows)
    print("[2/5] 流量画像 %s：%d 条流，%s" % (args.profile, n_flows, fstats))

    scenarios = make_scenarios(topo)
    if args.scenarios:
        keep = set(args.scenarios.split(","))
        scenarios = {k: v for k, v in scenarios.items() if k in keep}
    print("[3/5] 跑 %d 个场景（真转发）..." % len(scenarios))
    results, scen_export = {}, {}
    for name, (desc, opts) in scenarios.items():
        opts.seed = args.seed
        res = run_sim(topo, flows, opts)
        results[name] = res
        scen_export[name] = _export_scenario(topo, res, desc)
        w_ecmp = analysis.worst_ratio(scen_export[name]["boundary"], True)
        w_all = analysis.worst_ratio(scen_export[name]["boundary"], False)
        print("    %-18s ECMP边界最差 max/mean=%.2f（含确定性边界 %.2f）乱序=%d" %
              (name, w_ecmp, w_all, res.reorder_pkts))

    print("[4/5] 归因分析（基于 baseline + 各改法实测）...")
    base = results.get("baseline") or next(iter(results.values()))
    bstats = analysis.boundary_stats(topo, base)
    polar = analysis.polarization(topo, base)
    asym = analysis.asymmetry(topo)
    eleph = analysis.elephant_attribution(topo, base)
    experiments = {n: analysis.worst_ratio(scen_export[n]["boundary"], True)
                   for n in scen_export}
    diag = analysis.diagnose(topo, base, bstats, polar, asym, eleph, experiments)
    print("    诊断：%s" % diag["primary"])
    for f in diag["findings"]:
        print("      - %s：%s" % (f["cause"], f["evidence"]))

    rec = None
    if not args.no_recommend:
        print("[5/5] 搜索推荐配置（每个候选都真跑转发）...")
        rec = recommend(topo, flows)
        print("    推荐：%s（最差 max/mean=%.2f，乱序 %.4f%%）" %
              (rec["best_name"], rec["worst_ratio"], rec["reorder_ratio"] * 100))
    else:
        print("[5/5] 跳过推荐（--no-recommend）")

    report = {
        "meta": {"topo": topo.name, "n_switches": len(topo.switches),
                 "n_links": len(topo.links), "capacity_gbps": topo.capacity_gbps,
                 "profile": args.profile, "n_flows": n_flows,
                 "total_bytes": fstats["total_bytes"],
                 "duration_s": base.duration_s, "seed": args.seed,
                 "flow_stats": fstats},
        "switches": [{"id": s, "layer": topo.layer_of[s],
                      "idx": topo.switches[s]["index"]} for s in topo.switches],
        "neighbors": topo.neighbors,
        "links": [{"id": "%s|%s" % l, "a": l[0], "b": l[1]} for l in topo.links],
        "scenarios": scen_export,
        "analysis": {"polar": polar, "asym": asym, "elephant": eleph,
                     "diag": diag},
        "recommendation": rec,
    }
    os.makedirs(args.out, exist_ok=True)
    jpath = os.path.join(args.out, "results.json")
    hpath = os.path.join(args.out, "report.html")
    with open(jpath, "w") as f:
        json.dump(report, f, ensure_ascii=False)
    with open(hpath, "w") as f:
        f.write(render_html(report, "%s/%s" % (topo.name, args.profile)))
    print("完成，用时 %.1fs\n  %s\n  %s" % (time.time() - t0, jpath, hpath))


if __name__ == "__main__":
    main()

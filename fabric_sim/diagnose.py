from __future__ import annotations

import math
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from .engine import SimulationConfig, ideal_directional_loads, run_forward
from .metrics import distribution_stats, effective_count


def _directed_utilities(report: Dict[str, Any]) -> List[float]:
    # One value per physical full-duplex link: its busiest direction.  This
    # avoids treating an idle reverse direction as a second imbalanced link.
    return [float(link["utilization"]) for link in report.get("link_loads", [])]


def _balance_metric(report: Dict[str, Any]) -> Dict[str, float]:
    stats = distribution_stats(_directed_utilities(report))
    hot = sum(1 for v in _directed_utilities(report) if v >= 0.8)
    warm = sum(1 for v in _directed_utilities(report) if 0.5 <= v < 0.8)
    return {
        "cv": stats["cv"],
        "gini": stats["gini"],
        "p95": stats["p95"],
        "max": stats["max"],
        "mean": stats["mean"],
        "hot_direction_count": float(hot),
        "warm_direction_count": float(warm),
    }


def _nmi_from_matrix(matrix: Dict[str, Dict[str, Any]]) -> float:
    cells = [max(0, int(c.get("records", 0))) for c in matrix.values()]
    total = sum(cells)
    if total <= 0:
        return 0.0

    row_totals: Dict[int, int] = {}
    col_totals: Dict[int, int] = {}
    parsed = []
    for cell in matrix.values():
        r = int(cell["upstream_index"])
        c = int(cell["downstream_index"])
        n = max(0, int(cell.get("records", 0)))
        if n == 0:
            continue
        parsed.append((r, c, n))
        row_totals[r] = row_totals.get(r, 0) + n
        col_totals[c] = col_totals.get(c, 0) + n

    def h(marginals: Dict[int, int]) -> float:
        hh = 0.0
        for n in marginals.values():
            p = n / total
            if p > 0:
                hh -= p * math.log(p)
        return hh

    mi = 0.0

    for r, c, n in parsed:
        pxy = n / total
        px = row_totals[r] / total
        py = col_totals[c] / total
        if pxy > 0 and px > 0 and py > 0:
            mi += pxy * math.log(pxy / (px * py))
    hu, hd = h(row_totals), h(col_totals)
    denom = math.sqrt(hu * hd) if hu > 0 and hd > 0 else 0.0
    return max(0.0, min(1.0, mi / denom)) if denom > 1e-12 else 0.0


def analyze_polarization(report: Dict[str, Any]) -> Dict[str, Any]:
    configs = {c["node_id"]: c for c in report.get("switch_configs", [])}
    pair_rows: List[Dict[str, Any]] = []

    for pair in report.get("pair_stats", []):
        total_bytes = float(pair.get("bytes", 0))
        total_records = int(pair.get("records", 0))
        if total_bytes <= 0:
            continue

        groups: List[Dict[str, Any]] = []
        weighted_distinct = 0.0
        weighted_effective_all = 0.0
        # Within real multi-member downstream ECMP groups.  Record-weighted
        # metrics detect hash correlation; byte-weighted metrics measure impact
        # and can be dominated by elephants without proving polarization.
        hash_group_bytes = 0.0
        hash_group_concentration_bytes = 0.0
        hash_group_effective_byte_sum = 0.0
        hash_group_records = 0
        hash_group_concentration_records = 0.0
        hash_group_effective_record_sum = 0.0

        for up in pair.get("upstream_egresses", {}).values():
            up_bytes = float(up.get("bytes", 0))
            if up_bytes <= 0:
                continue
            downstream = list(up.get("downstream_egresses", {}).values())
            byte_dist = {d["egress_key"]: float(d.get("bytes", 0)) for d in downstream}
            distinct = len([v for v in byte_dist.values() if v > 0])
            eff = effective_count(byte_dist)
            top_share = max(byte_dist.values()) / up_bytes if byte_dist else 1.0
            down_group_sizes = [int(d.get("group_size", 1)) for d in downstream]
            max_down_group = max(down_group_sizes or [1])

            ecmp_group_rows = []
            for dg in up.get("downstream_groups", {}).values():
                dg_bytes = float(dg.get("bytes", 0))
                dg_dist = {
                    k: float(v.get("bytes", 0))
                    for k, v in dg.get("egresses", {}).items()
                }
                dg_eff = effective_count(dg_dist)
                dg_top = max(dg_dist.values()) / dg_bytes if dg_dist and dg_bytes else 1.0
                dg_records = int(dg.get("records", 0) or 0)
                dg_record_dist = {
                    k: max(0, int(v.get("records", 0) or 0))
                    for k, v in dg.get("egresses", {}).items()
                }
                dg_record_eff = effective_count(dg_record_dist)
                dg_record_top = (
                    max(dg_record_dist.values()) / dg_records
                    if dg_record_dist and dg_records
                    else 1.0
                )
                dg_size = int(dg.get("group_size", 1) or 1)
                ecmp_group_rows.append(
                    {
                        "group_key": dg.get("group_key"),
                        "group_size": dg_size,
                        "bytes": dg_bytes,
                        "records": dg_records,
                        "distinct_egress_count": len([v for v in dg_dist.values() if v > 0]),
                        "effective_egress_count": dg_eff,
                        "top_share": dg_top,
                        "record_effective_egress_count": dg_record_eff,
                        "record_top_share": dg_record_top,
                        "egresses": sorted(
                            [
                                {
                                    "egress_key": k,
                                    "bytes": vv,
                                    "byte_share": vv / dg_bytes if dg_bytes else 0.0,
                                    "records": dg["egresses"][k].get("records", 0),
                                    "record_share": (
                                        dg["egresses"][k].get("records", 0) / dg_records
                                        if dg_records
                                        else 0.0
                                    ),
                                }
                                for k, vv in dg_dist.items()
                            ],
                            key=lambda x: x["bytes"],
                            reverse=True,
                        ),
                    }
                )
                if dg_size > 1:
                    hash_group_bytes += dg_bytes
                    hash_group_concentration_bytes += dg_bytes * dg_top
                    hash_group_effective_byte_sum += dg_bytes * dg_eff
                    hash_group_records += dg_records
                    hash_group_concentration_records += dg_records * dg_record_top
                    hash_group_effective_record_sum += dg_records * dg_record_eff

            row = {
                "upstream_egress": up["egress_key"],
                "upstream_selected_index": up.get("selected_index"),
                "upstream_group_size": up.get("group_size"),
                "bytes": up_bytes,
                "records": up.get("records", 0),
                # These two answer the literal operational question across all
                # destination prefixes carried by this upstream egress.
                "distinct_downstream_egress_count": distinct,
                "effective_downstream_egress_count": eff,
                "top_downstream_share": top_share,
                "downstream_group_size_observed": max_down_group,
                "hash_choice_at_downstream": any(
                    g["group_size"] > 1 for g in ecmp_group_rows
                ),
                "single_egress_due_to_topology": max_down_group <= 1,
                "ecmp_groups": sorted(
                    ecmp_group_rows, key=lambda g: g["bytes"], reverse=True
                ),
                "downstream": sorted(
                    [
                        {
                            "egress_key": d["egress_key"],
                            "bytes": d.get("bytes", 0),
                            "byte_share": float(d.get("bytes", 0)) / up_bytes,
                            "selected_index": d.get("selected_index"),
                            "group_size": d.get("group_size"),
                            "selection_method": d.get("selection_method"),
                        }
                        for d in downstream
                    ],
                    key=lambda x: x["bytes"],
                    reverse=True,
                ),
            }
            groups.append(row)

            weight = up_bytes / total_bytes
            weighted_distinct += weight * distinct
            weighted_effective_all += weight * eff

        # Concentration normalized over bytes that enter a real multi-member
        # downstream hash/ECMP group.  Single-member route groups are topology,
        # not hash polarization.
        byte_concentration = (
            hash_group_concentration_bytes / hash_group_bytes
            if hash_group_bytes > 0
            else 0.0
        )
        byte_effective = (
            hash_group_effective_byte_sum / hash_group_bytes
            if hash_group_bytes > 0
            else 0.0
        )
        concentration = (
            hash_group_concentration_records / hash_group_records
            if hash_group_records > 0
            else 0.0
        )
        hash_effective = (
            hash_group_effective_record_sum / hash_group_records
            if hash_group_records > 0
            else 0.0
        )
        meaningful_weight = (
            hash_group_records / total_records if total_records else 0.0
        )

        same_index_bytes = 0
        same_index_records = 0
        chance_weighted = 0.0
        matrix_total = 0
        for cell in pair.get("index_matrix", {}).values():
            b = float(cell.get("bytes", 0))
            r = int(cell.get("records", 0))
            matrix_total += r
            ug = int(cell.get("upstream_group_size", 1) or 1)
            dg = int(cell.get("downstream_group_size", 1) or 1)
            if ug > 1 and dg > 1:
                chance_weighted += r / max(2, dg)
                if int(cell.get("upstream_index")) == int(cell.get("downstream_index")):
                    same_index_bytes += b
                    same_index_records += r
        same_index_rate = (
            same_index_records / matrix_total if matrix_total > 0 else 0.0
        )
        expected_same = chance_weighted / matrix_total if matrix_total else 0.0
        same_index_lift = 0.0
        if 1.0 - expected_same > 1e-9:
            same_index_lift = max(
                0.0, min(1.0, (same_index_rate - expected_same) / (1.0 - expected_same))
            )

        nmi = _nmi_from_matrix(pair.get("index_matrix", {}))
        # For a fixed physical switch pair U is constant, so NMI is often zero
        # by construction.  Keep it as secondary context only.
        score = max(
            0.0,
            min(
                1.0,
                0.80 * concentration + 0.20 * same_index_lift,
            ),
        )

        up_cfg = configs.get(pair["upstream_node"], {})
        down_cfg = configs.get(pair["downstream_node"], {})
        same_hash_config = bool(
            up_cfg
            and down_cfg
            and up_cfg.get("algorithm") == down_cfg.get("algorithm")
            and list(up_cfg.get("fields") or []) == list(down_cfg.get("fields") or [])
            and up_cfg.get("seed") == down_cfg.get("seed")
        )

        polarized = bool(
            hash_group_records >= 30
            and meaningful_weight >= 0.25
            and score >= 0.72
            and 0 < hash_effective <= 1.25
        )
        pair_rows.append(
            {
                "pair_key": pair["pair_key"],
                "upstream_node": pair["upstream_node"],
                "downstream_node": pair["downstream_node"],
                "upstream_name": pair.get("upstream_name"),
                "downstream_name": pair.get("downstream_name"),
                "tier_pair": pair.get("tier_pair"),
                "bytes": total_bytes,
                "records": total_records,
                "polarization_score": score,
                "polarized": polarized,
                "conditional_top_share": concentration,
                "record_conditional_top_share": concentration,
                "byte_conditional_top_share": byte_concentration,
                "within_ecmp_group_effective_egresses": hash_effective,
                "byte_within_ecmp_group_effective_egresses": byte_effective,
                "hash_group_records": hash_group_records,
                "meaningful_hash_record_share": meaningful_weight,
                "meaningful_hash_byte_share": hash_group_bytes / total_bytes if total_bytes else 0.0,
                "weighted_distinct_downstream_egresses": weighted_distinct,
                "weighted_effective_downstream_egresses": weighted_effective_all,
                "same_index_rate": same_index_rate,
                "expected_same_index_rate": expected_same,
                "same_index_lift": same_index_lift,
                "normalized_mutual_information": nmi,
                "same_hash_configuration": same_hash_config,
                "groups": sorted(groups, key=lambda g: g["bytes"], reverse=True),
            }
        )

    pair_rows.sort(key=lambda p: p["polarization_score"], reverse=True)
    strongest = pair_rows[0] if pair_rows else None
    tier_rollup: Dict[str, Dict[str, Any]] = {}
    for p in pair_rows:
        key = p["tier_pair"]
        row = tier_rollup.setdefault(
            key,
            {
                "tier_pair": key,
                "pair_count": 0,
                "polarized_pair_count": 0,
                "max_score": 0.0,
                "bytes": 0,
                "weighted_effective_egresses": 0.0,
            },
        )
        row["pair_count"] += 1
        row["polarized_pair_count"] += int(p["polarized"])
        row["max_score"] = max(row["max_score"], p["polarization_score"])
        row["bytes"] += p["bytes"]
        row["weighted_effective_egresses"] += (
            p["weighted_effective_downstream_egresses"] * p["bytes"]
        )
    for row in tier_rollup.values():
        row["weighted_effective_egresses"] /= row["bytes"] if row["bytes"] else 1

    polarized_pairs = [p for p in pair_rows if p["polarized"]]
    score = max((p["polarization_score"] for p in pair_rows), default=0.0)
    return {
        "score": score,
        "detected": len(polarized_pairs) > 0,
        "polarized_pair_count": len(polarized_pairs),
        "strongest_pair": strongest,
        "tier_rollup": sorted(tier_rollup.values(), key=lambda x: x["max_score"], reverse=True),
        "pairs": pair_rows,
        "explanation": (
            "A polarized pair has nearly all bytes from one upstream egress "
            "entering one downstream hash-selected egress, with effective "
            "egress count close to 1 despite a multi-member ECMP group."
        ),
    }


def _topology_asymmetry(
    report: Dict[str, Any], internal: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    topo = internal["topology"] if internal else None
    cap_values = [lk["capacity_gbps"] for lk in report.get("link_loads", [])]
    cap_stats = distribution_stats(cap_values)
    degrees: List[float] = []
    tier_degree_cvs: List[float] = []
    if topo is not None:
        degrees = [
            float(len(topo.fabric_adj.get(n.id, [])))
            for n in topo.nodes
            if n.kind == "switch"
        ]
        for tier in (0, 1, 2):
            tier_degrees = [
                float(len(topo.fabric_adj.get(n.id, [])))
                for n in topo.nodes
                if n.kind == "switch" and n.tier == tier
            ]
            if len(tier_degrees) > 1:
                tier_degree_cvs.append(distribution_stats(tier_degrees)["cv"])
    degree_stats = distribution_stats(degrees)
    peer_degree_cv = max(tier_degree_cvs, default=degree_stats["cv"])

    uniform_cv = 0.0
    uniform_max = 0.0
    if topo is not None:
        access_ids = [n.id for n in topo.tier_nodes(0)]
        demand: Dict[Tuple[int, int], float] = {}
        for a in access_ids:
            for d in access_ids:
                if a != d:
                    demand[(a, d)] = 1.0
        pred = ideal_directional_loads(topo, demand, None)
        window_s = float(report.get("config", {}).get("simulation", {}).get("window_ms", 100.0)) / 1000.0
        peer_groups: Dict[str, List[float]] = {}
        for lk in topo.fabric_links:
            cap_bps = lk.capacity_gbps * 1e9
            u_ab = pred.get(f"{lk.id}:{lk.a}>{lk.b}", 0.0) * 8.0 / cap_bps / window_s
            u_ba = pred.get(f"{lk.id}:{lk.b}>{lk.a}", 0.0) * 8.0 / cap_bps / window_s
            ta = topo.node_by_id[lk.a].tier
            tb = topo.node_by_id[lk.b].tier
            key = f"T{min(ta, tb)}-T{max(ta, tb)}"
            peer_groups.setdefault(key, []).append(max(u_ab, u_ba))
        group_cvs = [distribution_stats(v)["cv"] for v in peer_groups.values() if len(v) > 1]
        vals = [u for group in peer_groups.values() for u in group]
        st = distribution_stats(vals)
        # Compare links with the same topological role; normal tier-to-tier
        # load differences are not asymmetry.
        uniform_cv = max(group_cvs) if group_cvs else st["cv"]
        uniform_max = st["max"]

    configured_asym = float(report.get("topology", {}).get("config", {}).get("asymmetry", 0.0) or 0.0)
    score = max(
        0.0,
        min(
            1.0,
            0.55 * min(1.0, uniform_cv / 0.18)
            + 0.20 * min(1.0, cap_stats["cv"] / 0.35)
            + 0.15 * min(1.0, peer_degree_cv / 0.15)
            + 0.10 * configured_asym,
        ),
    )
    actual_ideal_peer_cv = 0.0
    if topo is not None:
        actual_groups: Dict[str, List[float]] = {}
        for lk in report.get("link_loads", []):
            topo_link = topo.links[lk["link_index"]]
            ta = topo.node_by_id[topo_link.a].tier
            tb = topo.node_by_id[topo_link.b].tier
            key = f"T{min(ta, tb)}-T{max(ta, tb)}"
            actual_groups.setdefault(key, []).append(float(lk["predicted_utilization"]))
        cvs = [distribution_stats(v)["cv"] for v in actual_groups.values() if len(v) > 1]
        actual_ideal_peer_cv = max(cvs, default=0.0)

    return {
        "score": max(0.0, min(1.0, score)),
        "asymmetric": score >= 0.55,
        "capacity_cv": cap_stats["cv"],
        "degree_cv": degree_stats["cv"],
        "peer_degree_cv": peer_degree_cv,
        "uniform_demand_ideal_cv": uniform_cv,
        "uniform_demand_ideal_max_utilization": uniform_max,
        "configured_asymmetry": configured_asym,
        "actual_demand_ideal_cv": report.get("prediction", {}).get("ideal_predicted", {}).get("cv", 0.0),
        "actual_demand_ideal_peer_cv": actual_ideal_peer_cv,
    }


def _link_findings(
    report: Dict[str, Any], internal: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    dirs: List[Dict[str, Any]] = []
    for lk in report.get("link_loads", []):
        for direction in ("ab", "ba"):
            d = dict(lk[direction])
            d["physical_link_id"] = lk["link_id"]
            dirs.append(d)
    dirs.sort(key=lambda d: d["utilization"], reverse=True)
    utils = [d["utilization"] for d in dirs]
    stats = distribution_stats(utils)

    flow_map = {f.id: f for f in internal["flows"]} if internal else {}
    link_flows = internal.get("link_flows", {}) if internal else {}

    def attach_flows(d: Dict[str, Any], limit: int = 5) -> Dict[str, Any]:
        item = dict(d)
        total = float(d.get("bytes", 0))
        buckets = link_flows.get(d["dkey"], {}) if internal else {}
        top = sorted(buckets.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        item["top_flows"] = []
        top1_share = 0.0
        top5_share = 0.0
        for i, (fid, b) in enumerate(top):
            f = flow_map.get(fid)
            share = b / total if total else 0.0
            if i == 0:
                top1_share = share
            top5_share += share
            item["top_flows"].append(
                {
                    "flow_id": fid,
                    "bytes_on_link": b,
                    "link_byte_share": share,
                    "src_ip": getattr(f, "src_ip", None),
                    "dst_ip": getattr(f, "dst_ip", None),
                    "src_port": getattr(f, "src_port", None),
                    "dst_port": getattr(f, "dst_port", None),
                    "size_bytes": getattr(f, "size_bytes", None),
                    "size_class": getattr(f, "size_class", None),
                }
            )
        item["top1_flow_share"] = top1_share
        item["top5_flow_share"] = top5_share
        return item

    hottest = [attach_flows(d) for d in dirs[:12]]
    coldest = [attach_flows(d) for d in dirs[-12:]]
    hot_links = [attach_flows(d) for d in dirs if d["utilization"] >= 0.8]
    relative_hot = [
        d for d in dirs if d["utilization"] > max(0.35, stats["mean"] + 1.5 * stats["stdev"])
    ]
    return {
        "directed_stats": stats,
        "hot_threshold_0_8_count": len(hot_links),
        "relative_hot_count": len(relative_hot),
        "hottest": hottest,
        "coldest": list(reversed(coldest)),
        "hot_links_with_flows": hot_links,
        "mean_hot_top1_flow_share": (
            sum(d["top1_flow_share"] for d in hottest[:10]) / min(10, len(hottest))
            if hottest
            else 0.0
        ),
    }


def _counterfactuals(
    report: Dict[str, Any], internal: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    if internal is None:
        return {}
    cfg: SimulationConfig = internal["config"]
    topo = internal["topology"]
    flows = internal["flows"]
    base = _balance_metric(report)

    # Unique per-switch seeds, preserving algorithm/fields/ECMP widths.
    unique_sw = {
        str(nid): {
            "algorithm": s["algorithm"],
            "fields": list(s["fields"]),
            "ecmp_paths": s["ecmp_paths"],
            "seed_mode": "node",
        }
        for nid, s in internal["settings"].items()
    }
    seed_cfg = replace(
        cfg,
        switch_configs=unique_sw,
        options={"collect_flow_links": False, "collect_chunk_paths": False},
    )
    seed_report, seed_internal = run_forward(seed_cfg, topo, flows)
    seed_balance = _balance_metric(seed_report)
    seed_pol = analyze_polarization(seed_report)

    exact_sw = {
        str(nid): {
            "algorithm": s["algorithm"],
            "fields": list(s["fields"]),
            "seed": s["seed"],
            "ecmp_paths": s["ecmp_paths"],
        }
        for nid, s in internal["settings"].items()
    }
    elephant_cfg = replace(
        cfg,
        switch_configs=exact_sw,
        strategy={**cfg.strategy, "mode": "elephant_aware"},
        options={"collect_flow_links": False, "collect_chunk_paths": False},
    )
    ele_report, _ = run_forward(elephant_cfg, topo, flows)
    ele_balance = _balance_metric(ele_report)

    def gain(before: float, after: float) -> float:
        if before <= 1e-9:
            return 0.0
        return max(-1.0, min(1.0, (before - after) / before))

    return {
        "independent_seeds": {
            "balance": seed_balance,
            "cv_improvement": gain(base["cv"], seed_balance["cv"]),
            "max_utilization_reduction": max(0.0, base["max"] - seed_balance["max"]),
            "polarization_score": seed_pol["score"],
            "polarized_pair_count": seed_pol["polarized_pair_count"],
        },
        "elephant_scheduling": {
            "balance": ele_balance,
            "cv_improvement": gain(base["cv"], ele_balance["cv"]),
            "max_utilization_reduction": max(0.0, base["max"] - ele_balance["max"]),
        },
    }


def diagnose(
    report: Dict[str, Any],
    internal: Optional[Dict[str, Any]] = None,
    run_counterfactuals: bool = True,
) -> Dict[str, Any]:
    balance = _balance_metric(report)
    polarization = analyze_polarization(report)
    topology = _topology_asymmetry(report, internal)
    links = _link_findings(report, internal)
    traffic = report.get("traffic_summary", {})

    elephant_byte_share = float(traffic.get("elephant_byte_share", 0.0))
    top1pct_share = float(traffic.get("top1pct_flow_byte_share", 0.0))
    hot_dominance = float(links.get("mean_hot_top1_flow_share", 0.0))
    elephant_score = max(
        min(1.0, 0.45 * elephant_byte_share + 0.25 * top1pct_share),
        min(1.0, 0.75 * hot_dominance + 0.25 * elephant_byte_share),
    )
    destination_score = min(
        1.0,
        max(
            float(traffic.get("top4_ip_share", 0.0)),
            0.7 * float(traffic.get("top4_destination_share", 0.0)),
        ),
    )
    demand_ideal_peer_cv = float(topology.get("actual_demand_ideal_peer_cv", 0.0))

    counterfactuals = _counterfactuals(report, internal) if run_counterfactuals and internal else {}
    seed_gain = float(counterfactuals.get("independent_seeds", {}).get("cv_improvement", 0.0))
    ele_gain = float(counterfactuals.get("elephant_scheduling", {}).get("cv_improvement", 0.0))

    if polarization["detected"]:
        pol_causal = 0.55 + 0.25 * polarization["score"] + 0.20 * max(0.0, seed_gain)
    else:
        # A high maximum over tiny groups is evidence of finite-sample
        # concentration, not a confirmed network-wide polarization pattern.
        pol_causal = 0.25 * polarization["score"] + 0.10 * max(0.0, seed_gain)
    ele_causal = (
        0.35 * elephant_score
        + 0.35 * min(1.0, hot_dominance / 0.55)
        + 0.30 * max(0.0, ele_gain)
    )
    topo_causal = topology["score"]
    dest_causal = (
        0.60 * destination_score
        + 0.40 * min(1.0, demand_ideal_peer_cv / 0.35)
    )

    ranked = [
        {
            "cause": "hash_polarization",
            "score": max(0.0, min(1.0, pol_causal)),
            "detected": polarization["detected"],
            "evidence": [
                f"最强相关交换级 {polarization['strongest_pair']['tier_pair'] if polarization['strongest_pair'] else 'n/a'}，极化分数 {polarization['score']:.2f}",
                f"独立种子反事实 CV 改善 {seed_gain * 100:.1f}%",
            ],
        },
        {
            "cause": "elephant_flows",
            "score": max(0.0, min(1.0, ele_causal)),
            "detected": elephant_score >= 0.45 or ele_gain >= 0.2,
            "evidence": [
                f"大流字节占比 {elephant_byte_share * 100:.1f}%，Top 1% 流占比 {top1pct_share * 100:.1f}%",
                f"最热 10 条方向链路平均 Top1 流占比 {hot_dominance * 100:.1f}%",
                f"大流单独调度反事实 CV 改善 {ele_gain * 100:.1f}%",
            ],
        },
        {
            "cause": "topology_asymmetry",
            "score": max(0.0, min(1.0, topo_causal)),
            "detected": topology["asymmetric"],
            "evidence": [
                f"均匀全互联需求下理想 ECMP 负载 CV={topology['uniform_demand_ideal_cv']:.3f}",
                f"容量 CV={topology['capacity_cv']:.3f}，度数 CV={topology['degree_cv']:.3f}",
            ],
        },
        {
            "cause": "destination_concentration",
            "score": max(0.0, min(1.0, dest_causal)),
            "detected": destination_score >= 0.55,
            "evidence": [
                f"Top4 目的 IP 字节占比 {float(traffic.get('top4_ip_share', 0)) * 100:.1f}%",
                f"实际需求同角色链路理想 ECMP CV={demand_ideal_peer_cv:.3f}，均匀需求 CV={topology['uniform_demand_ideal_cv']:.3f}",
            ],
        },
    ]
    ranked.sort(key=lambda x: x["score"], reverse=True)

    significant_imbalance = balance["cv"] >= 0.22 or balance["max"] >= 0.7
    if not significant_imbalance:
        primary = "balanced"
        headline = "当前批次没有显著链路负载不均；仍可查看逐级哈希相关性。"
    else:
        primary = ranked[0]["cause"]
        headline = {
            "hash_polarization": "主要迹象指向逐级哈希选择相关/极化：同一上游出口的流量在下一级仍集中到同一个出口。",
            "elephant_flows": "主要迹象指向少数大流：热链路上单流占比高，单独调度后均衡明显改善。",
            "topology_asymmetry": "主要迹象指向拓扑/容量不对称：即使理想均匀 ECMP 预测也已经明显不均。",
            "destination_concentration": "主要迹象指向目的地址集中：理想 ECMP 也会在少数目的侧链路上形成热点。",
        }.get(primary, "存在负载不均。")

    return {
        "primary_cause": primary,
        "headline": headline,
        "ranked_causes": ranked,
        "balance": balance,
        "polarization": polarization,
        "topology_asymmetry": topology,
        "links": links,
        "counterfactuals": counterfactuals,
        "thresholds": {
            "hot_utilization": 0.8,
            "significant_cv": 0.22,
            "polarization_score": 0.68,
        },
    }

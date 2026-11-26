from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List, Tuple

from .diagnose import analyze_polarization, diagnose
from .engine import run_forward
from .hashing import HASH_ALGORITHMS, stable_seed
from .metrics import distribution_stats
from .remediate import FIELD_PROFILES, compact_result, prepare_inputs


def _score_report(report: Dict[str, Any]) -> Dict[str, float]:
    utils = [float(link["utilization"]) for link in report["link_loads"]]
    stats = distribution_stats(utils)
    pol = analyze_polarization(report)
    pearson = report["prediction"].get(
        "physical_pearson_utilization", report["prediction"]["pearson_utilization"]
    )
    rmse = report["prediction"].get(
        "physical_rmse_utilization", report["prediction"]["rmse_utilization"]
    )
    prediction_penalty = max(0.0, 1.0 - max(-1.0, min(1.0, pearson)))
    # Lower is better.  CV is the main balancing objective; correlation and
    # deviation from ideal ECMP prediction are secondary.
    score = stats["cv"] + 0.18 * pol["score"] + 0.20 * prediction_penalty
    return {
        "score": score,
        "cv": stats["cv"],
        "gini": stats["gini"],
        "p95": stats["p95"],
        "max_utilization": stats["max"],
        "polarization_score": pol["score"],
        "polarized_pair_count": float(pol["polarized_pair_count"]),
        "prediction_pearson": pearson,
        "prediction_rmse": rmse,
    }


def _switch_ecmp_widths(topo: Any) -> Dict[int, int]:
    access_ids = [n.id for n in topo.tier_nodes(0)]
    widths = {n.id: 1 for n in topo.nodes if n.kind == "switch"}
    for dst in access_ids:
        distances = topo.bfs_distances(dst)
        for node_id in widths:
            group = topo.ecmp_group(node_id, dst, distances)
            if group:
                widths[node_id] = max(widths[node_id], len(group))
    return widths


def recommend_configuration(payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    cfg, topo, flows = prepare_inputs(payload)

    candidate_rows: List[Dict[str, Any]] = []
    best = None
    best_report = None

    # Search a compact but real set of hash functions and field sets.  Every
    # candidate is evaluated by actually forwarding the supplied flows.
    for algorithm in HASH_ALGORITHMS:
        for profile_id, field_name, fields in FIELD_PROFILES[:3]:
            candidate_cfg = replace(
                cfg,
                hash={
                    **cfg.hash,
                    "algorithm": algorithm,
                    "fields": list(fields),
                    "seed_mode": "node",
                    "ecmp_paths": 0,
                },
                switch_configs={},
                strategy={**cfg.strategy, "mode": "flow_hash"},
                options={"collect_flow_links": False, "collect_chunk_paths": False},
            )
            report, _internal = run_forward(candidate_cfg, topo, flows)
            metrics = _score_report(report)
            row = {
                "algorithm": algorithm,
                "field_profile": profile_id,
                "field_profile_name": field_name,
                "fields": list(fields),
                **metrics,
            }
            candidate_rows.append(row)
            if best is None or metrics["score"] < best["score"]:
                best = row
                best_report = report

    assert best is not None and best_report is not None

    widths = _switch_ecmp_widths(topo)
    topology_seed = int(cfg.topology.get("seed", 0) or 0)
    traffic_seed = int(cfg.traffic.get("seed", 0) or 0)
    base_seed = int(cfg.hash.get("seed", 1) or 1)

    switch_configs: Dict[str, Any] = {}
    used_seeds = set()
    for node in topo.nodes:
        if node.kind != "switch":
            continue
        seed = stable_seed(
            "fabric-recommend-v1",
            base_seed,
            topology_seed,
            traffic_seed,
            best["algorithm"],
            ",".join(best["fields"]),
            node.id,
        )
        # Deterministic collision resolution; statistically almost never used.
        original = seed
        nonce = 1
        while seed in used_seeds:
            seed = stable_seed(original, "collision", nonce)
            nonce += 1
        used_seeds.add(seed)
        switch_configs[str(node.id)] = {
            "algorithm": best["algorithm"],
            "fields": list(best["fields"]),
            "seed": seed,
            "seed_mode": "node",
            "ecmp_paths": int(widths.get(node.id, 1)),
            "recommended_ecmp_paths": int(widths.get(node.id, 1)),
        }

    recommended_cfg = replace(
        cfg,
        hash={
            **cfg.hash,
            "algorithm": best["algorithm"],
            "fields": list(best["fields"]),
            "seed_mode": "node",
            "ecmp_paths": 0,
        },
        switch_configs=switch_configs,
        strategy={**cfg.strategy, "mode": "flow_hash"},
        options={"collect_flow_links": False},
    )
    rec_report, rec_internal = run_forward(recommended_cfg, topo, flows)
    rec_diag = diagnose(rec_report, rec_internal, run_counterfactuals=False)
    expected = compact_result(rec_report, rec_diag)

    baseline_report, baseline_internal = run_forward(
        replace(cfg, options={"collect_flow_links": False}), topo, flows
    )
    baseline_diag = diagnose(baseline_report, baseline_internal, run_counterfactuals=False)

    # Strategy guidance from the supplied traffic.
    traffic_summary = baseline_report.get("traffic_summary", {})
    strategy_recommendation: Dict[str, Any] = {
        "mode": "flow_hash",
        "chunk_bytes": None,
        "elephant_threshold_bytes": None,
        "reason": "当前流量下普通五元组哈希配合独立交换机种子即可。",
    }
    if baseline_diag["ranked_causes"][0]["cause"] == "elephant_flows" or baseline_diag[
        "counterfactuals"
    ].get("elephant_scheduling", {}).get("cv_improvement", 0) > 0.15:
        strategy_recommendation = {
            "mode": "elephant_aware",
            "elephant_threshold_bytes": 5_000_000,
            "chunk_bytes": None,
            "reason": "热链路上大流占比高，建议阈值 5 MB 识别后由控制器/调度器为大象流单独选低负载出口。",
        }
    elif traffic_summary.get("elephant_byte_share", 0) > 0.35:
        strategy_recommendation = {
            "mode": "chunk_spray",
            "chunk_bytes": 65_536,
            "elephant_threshold_bytes": None,
            "reason": "存在一定大流且需要进一步拉平负载时，可用 64 KiB 小片段；需接受评估中的乱序率。",
        }

    candidate_rows.sort(key=lambda r: r["score"])
    return {
        "ok": True,
        "selected": {
            "algorithm": best["algorithm"],
            "fields": best["fields"],
            "seed_mode": "node",
            "ecmp_paths": 0,
            "note": "全局 ecmp_paths=0 表示允许所有最短路径；每台交换机的推荐整数为其最大 ECMP 组宽度。",
        },
        "switch_configs": switch_configs,
        "apply_payload": {
            "hash": {
                "algorithm": best["algorithm"],
                "fields": best["fields"],
                "seed_mode": "node",
                "ecmp_paths": 0,
            },
            "switch_configs": switch_configs,
        },
        "strategy_recommendation": strategy_recommendation,
        "candidates": candidate_rows,
        "baseline_compact": compact_result(baseline_report, baseline_diag),
        "expected_compact": expected,
        "switch_count": len(switch_configs),
    }

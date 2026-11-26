from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from .diagnose import diagnose
from .engine import SimulationConfig, run_forward, run_simulation
from .metrics import distribution_stats
from .topology import Topology, TopologyConfig, generate_topology
from .traffic import TrafficConfig, generate_traffic


FIELD_PROFILES: List[Tuple[str, str, List[str]]] = [
    (
        "five_tuple",
        "完整五元组",
        ["src_ip", "dst_ip", "src_port", "dst_port", "protocol"],
    ),
    (
        "l3_l4_ports",
        "IP+端口（不含协议号）",
        ["src_ip", "dst_ip", "src_port", "dst_port"],
    ),
    (
        "l3_only",
        "仅源/目的 IP",
        ["src_ip", "dst_ip"],
    ),
    (
        "ports_protocol",
        "端口+协议（不含 IP）",
        ["src_port", "dst_port", "protocol"],
    ),
]

CHUNK_SIZES = [262_144, 65_536, 16_384, 4_096]
ELEPHANT_THRESHOLDS = [1_000_000, 5_000_000, 20_000_000]


def _directed_vector(report: Dict[str, Any]) -> Tuple[List[float], List[float]]:
    # Physical-link busiest-direction utilization, matching the topology view.
    actual: List[float] = []
    predicted: List[float] = []
    for link in report.get("link_loads", []):
        actual.append(float(link["utilization"]))
        predicted.append(float(link["predicted_utilization"]))
    return actual, predicted


def _histogram(values: List[float], bins: Optional[List[float]] = None) -> List[Dict[str, Any]]:
    edges = bins or [i / 10.0 for i in range(11)] + [1.25, 1.5, 2.0, float("inf")]
    labels = [
        "0-10%",
        "10-20%",
        "20-30%",
        "30-40%",
        "40-50%",
        "50-60%",
        "60-70%",
        "70-80%",
        "80-90%",
        "90-100%",
        "100-125%",
        "125-150%",
        "150-200%",
        ">200%",
    ]
    counts = [0 for _ in range(len(labels))]
    for v in values:
        idx = 0
        while idx < len(edges) - 1 and v >= edges[idx + 1]:
            idx += 1
        counts[min(idx, len(labels) - 1)] += 1
    return [
        {"label": labels[i], "count": counts[i]}
        for i in range(len(labels))
    ]


def compact_result(report: Dict[str, Any], diagnosis: Dict[str, Any]) -> Dict[str, Any]:
    actual, predicted = _directed_vector(report)
    return {
        "summary": report.get("summary", {}),
        "balance": diagnosis["balance"],
        "prediction": {
            "rmse_utilization": report["prediction"].get(
                "physical_rmse_utilization", report["prediction"]["rmse_utilization"]
            ),
            "mae_utilization": report["prediction"].get(
                "physical_mae_utilization", report["prediction"]["mae_utilization"]
            ),
            "pearson_utilization": report["prediction"].get(
                "physical_pearson_utilization",
                report["prediction"]["pearson_utilization"],
            ),
            "actual_stats": report["prediction"].get(
                "physical_actual", report["prediction"]["actual"]
            ),
            "predicted_stats": report["prediction"].get(
                "physical_predicted", report["prediction"]["ideal_predicted"]
            ),
        },
        "polarization": {
            "score": diagnosis["polarization"]["score"],
            "detected": diagnosis["polarization"]["detected"],
            "polarized_pair_count": diagnosis["polarization"]["polarized_pair_count"],
            "strongest_tier_pair": (
                diagnosis["polarization"]["strongest_pair"]["tier_pair"]
                if diagnosis["polarization"]["strongest_pair"]
                else None
            ),
        },
        "reorder": report.get("reorder", {}),
        "actual_utilization": actual,
        "predicted_utilization": predicted,
        "actual_histogram": _histogram(actual),
        "predicted_histogram": _histogram(predicted),
    }


def _run_variant(
    base_cfg: SimulationConfig,
    topo: Topology,
    flows: List[Any],
    variant_id: str,
    name: str,
    description: str,
    hash_patch: Optional[Dict[str, Any]] = None,
    strategy_patch: Optional[Dict[str, Any]] = None,
    switch_configs: Optional[Dict[str, Any]] = None,
    apply_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = replace(
        base_cfg,
        hash={**base_cfg.hash, **(hash_patch or {})},
        strategy={**base_cfg.strategy, **(strategy_patch or {})},
        switch_configs=switch_configs if switch_configs is not None else base_cfg.switch_configs,
        options={"collect_flow_links": False},
    )
    report, internal = run_forward(cfg, topo, flows)
    diagnosis = diagnose(report, internal, run_counterfactuals=False)
    compact = compact_result(report, diagnosis)
    return {
        "id": variant_id,
        "name": name,
        "description": description,
        "apply_payload": apply_payload
        or {
            "hash": hash_patch or {},
            "strategy": strategy_patch or {},
            "switch_configs": switch_configs or {},
        },
        **compact,
    }


def prepare_inputs(
    payload: Optional[Dict[str, Any]] = None,
    topology: Optional[Topology] = None,
    flows: Optional[List[Any]] = None,
) -> Tuple[SimulationConfig, Topology, List[Any]]:
    cfg = payload if isinstance(payload, SimulationConfig) else SimulationConfig.from_dict(payload)
    if topology is None:
        topology = generate_topology(TopologyConfig.from_dict(cfg.topology))
    if flows is None:
        flows = generate_traffic(TrafficConfig.from_dict(cfg.traffic), topology)
    return cfg, topology, flows


def evaluate_remediations(
    payload: Optional[Dict[str, Any]] = None,
    topology: Optional[Topology] = None,
    flows: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    cfg, topo, flows = prepare_inputs(payload, topology, flows)
    baseline = run_simulation(cfg, topo, flows)

    variants: List[Dict[str, Any]] = []

    variants.append(
        _run_variant(
            cfg,
            topo,
            flows,
            "seed_level",
            "每级不同种子",
            "Access/Agg/Core 使用按层级派生的不同种子，保持字段、算法和 ECMP 数量不变。",
            hash_patch={"seed_mode": "level"},
            switch_configs={},
            apply_payload={"hash": {"seed_mode": "level"}, "switch_configs": {}},
        )
    )
    variants.append(
        _run_variant(
            cfg,
            topo,
            flows,
            "seed_node",
            "每台交换机独立种子",
            "种子按交换机 ID/名称唯一派生，最大程度消除相邻级之间的哈希对齐。",
            hash_patch={"seed_mode": "node"},
            switch_configs={},
            apply_payload={"hash": {"seed_mode": "node"}, "switch_configs": {}},
        )
    )

    for pid, label, fields in FIELD_PROFILES:
        variants.append(
            _run_variant(
                cfg,
                topo,
                flows,
                f"fields_{pid}",
                f"更换字段：{label}",
                "只改变参与哈希的头部字段，其他配置保持请求中的基线值。",
                hash_patch={"fields": fields},
                switch_configs={},
                apply_payload={"hash": {"fields": fields}, "switch_configs": {}},
            )
        )

    for threshold in ELEPHANT_THRESHOLDS:
        variants.append(
            _run_variant(
                cfg,
                topo,
                flows,
                f"elephant_{threshold}",
                f"大流单独调度（阈值 {threshold / 1_000_000:g} MB）",
                "超过阈值的流在检测字节之后，在每台交换机选择当前负载最低的等价出口。",
                strategy_patch={
                    "mode": "elephant_aware",
                    "elephant_threshold_bytes": threshold,
                },
                apply_payload={
                    "strategy": {
                        "mode": "elephant_aware",
                        "elephant_threshold_bytes": threshold,
                    }
                },
            )
        )

    for chunk_bytes in CHUNK_SIZES:
        variants.append(
            _run_variant(
                cfg,
                topo,
                flows,
                f"chunk_{chunk_bytes}",
                f"小片段切换路径（{chunk_bytes / 1024:g} KiB）",
                "每个片段把 chunk_id 加入哈希，独立选择 ECMP 成员；按路径排队/传播时延统计乱序。",
                strategy_patch={"mode": "chunk_spray", "chunk_bytes": chunk_bytes},
                apply_payload={
                    "strategy": {"mode": "chunk_spray", "chunk_bytes": chunk_bytes}
                },
            )
        )

    best_balance = min(variants, key=lambda v: v["balance"]["cv"]) if variants else None
    best_reorder_tradeoff = None
    chunk_variants = [v for v in variants if v["id"].startswith("chunk_")]
    if chunk_variants:
        # Among chunks with <=1% OFO packet rate, pick lowest CV; otherwise
        # retain the largest chunk as the conservative point.
        safe = [v for v in chunk_variants if v["reorder"].get("out_of_order_packet_rate", 1) <= 0.01]
        pool = safe or chunk_variants
        best_reorder_tradeoff = min(pool, key=lambda v: v["balance"]["cv"])

    return {
        "ok": True,
        "baseline": baseline,
        "variants": variants,
        "recommended_balance_variant": best_balance["id"] if best_balance else None,
        "recommended_chunk_tradeoff": best_reorder_tradeoff["id"]
        if best_reorder_tradeoff
        else None,
        "field_profiles": [
            {"id": pid, "name": name, "fields": fields}
            for pid, name, fields in FIELD_PROFILES
        ],
    }

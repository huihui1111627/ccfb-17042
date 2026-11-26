from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .hashing import stable_seed, select_egress_index
from .metrics import distribution_stats, mae, pearson, rmse
from .topology import Topology, TopologyConfig, generate_topology
from .traffic import TrafficConfig, generate_traffic, traffic_summary


DEFAULT_FIELDS = ["src_ip", "dst_ip", "src_port", "dst_port", "protocol"]


@dataclass
class SimulationConfig:
    topology: Dict[str, Any] = field(default_factory=dict)
    traffic: Dict[str, Any] = field(default_factory=dict)
    hash: Dict[str, Any] = field(default_factory=dict)
    strategy: Dict[str, Any] = field(default_factory=dict)
    simulation: Dict[str, Any] = field(default_factory=dict)
    switch_configs: Dict[str, Any] = field(default_factory=dict)
    options: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: Optional[Dict[str, Any]]) -> "SimulationConfig":
        p = dict(payload or {})
        hash_cfg = dict(p.get("hash") or {})
        strategy = dict(p.get("strategy") or {})
        simulation = dict(p.get("simulation") or {})
        options = dict(p.get("options") or {})

        # Convenience flat keys used by tests/CLI.
        for key in ("algorithm", "fields", "seed", "seed_mode", "ecmp_paths"):
            if key in p and key not in hash_cfg:
                hash_cfg[key] = p[key]
        for key in ("mode", "chunk_bytes", "elephant_threshold_bytes"):
            if key in p and key not in strategy:
                strategy[key] = p[key]
        if "window_ms" in p and "window_ms" not in simulation:
            simulation["window_ms"] = p["window_ms"]

        sw = p.get("switch_configs") or hash_cfg.pop("switch_configs", {}) or {}
        sw = {str(k): v for k, v in dict(sw).items()}
        return cls(
            topology=dict(p.get("topology") or {}),
            traffic=dict(p.get("traffic") or {}),
            hash=hash_cfg,
            strategy=strategy,
            simulation=simulation,
            switch_configs=sw,
            options=options,
        )


def _resolved_switch_settings(
    topo: Topology, cfg: SimulationConfig
) -> Dict[int, Dict[str, Any]]:
    h = cfg.hash
    default_algorithm = h.get("algorithm", "crc32")
    default_fields = list(h.get("fields") or DEFAULT_FIELDS)
    default_seed_mode = h.get("seed_mode", "same")
    default_seed = int(h.get("seed", 1))
    default_ecmp = int(h.get("ecmp_paths", 0) or 0)

    out: Dict[int, Dict[str, Any]] = {}
    for node in topo.nodes:
        if node.kind != "switch":
            continue
        ov = cfg.switch_configs.get(str(node.id), {}) or {}
        algorithm = ov.get("algorithm", default_algorithm)
        fields = list(ov.get("fields") or default_fields)
        seed_mode = ov.get("seed_mode", default_seed_mode)
        if "seed" in ov:
            seed = int(ov["seed"])
        elif seed_mode == "same":
            seed = default_seed
        elif seed_mode == "level":
            # Deliberately distinct constants plus a derived component.
            seed = stable_seed(default_seed, "level", node.tier, node.role)
        elif seed_mode == "node":
            seed = stable_seed(default_seed, "switch", node.id, node.name)
        else:
            raise ValueError(f"unknown seed_mode: {seed_mode}")
        ecmp_paths = int(ov.get("ecmp_paths", default_ecmp) or 0)
        out[node.id] = {
            "node_id": node.id,
            "algorithm": algorithm,
            "fields": fields,
            "seed": seed,
            "seed_mode": seed_mode,
            "ecmp_paths": ecmp_paths,
        }
    return out


def _active_group(
    topo: Topology,
    node_id: int,
    dst_access: int,
    distances: List[int],
    settings: Optional[Dict[int, Dict[str, Any]]] = None,
) -> List[Tuple[int, int]]:
    group = topo.ecmp_group(node_id, dst_access, distances)
    if settings is not None:
        limit = int(settings[node_id].get("ecmp_paths", 0) or 0)
        if limit > 0:
            group = group[: min(limit, len(group))]
    return group


def ideal_directional_loads(
    topo: Topology,
    demand_bytes: Dict[Tuple[int, int], float],
    settings: Optional[Dict[int, Dict[str, Any]]] = None,
) -> Dict[str, float]:
    """Fractional equal-cost-multipath prediction.

    For each destination access switch, traffic is propagated through the
    shortest-path DAG and split equally among the active ECMP next hops.
    """
    predicted: Dict[str, float] = {}
    destinations = {dst for (_src, dst) in demand_bytes.keys()}
    for dst in destinations:
        distances = topo.bfs_distances(dst)
        volume = [0.0] * len(topo.nodes)
        for (src, d), amount in demand_bytes.items():
            if d == dst:
                volume[src] += float(amount)

        reachable = [n.id for n in topo.nodes if distances[n.id] >= 0]
        reachable.sort(key=lambda nid: distances[nid], reverse=True)
        for node_id in reachable:
            amount = volume[node_id]
            if amount <= 0 or node_id == dst:
                continue
            group = _active_group(topo, node_id, dst, distances, settings)
            if not group:
                continue
            share = amount / len(group)
            for next_id, link_idx in group:
                link = topo.links[link_idx]
                key = f"{link.id}:{node_id}>{next_id}"
                predicted[key] = predicted.get(key, 0.0) + share
                volume[next_id] += share
    return predicted


def _packet_chunks(flow: Any, chunk_bytes: int) -> List[Dict[str, Any]]:
    mss = max(64, int(getattr(flow, "attributes", {}).get("mss_bytes", 1400) or 1400))
    target_packets = max(1, int(round(max(256, chunk_bytes) / mss)))
    total_packets = max(1, flow.packet_count)
    chunks: List[Dict[str, Any]] = []
    boundaries = list(range(0, total_packets, target_packets))
    for seq, start_pkt in enumerate(boundaries):
        pkt_count = min(target_packets, total_packets - start_pkt)
        end_pkt = start_pkt + pkt_count
        start_byte = round(flow.size_bytes * start_pkt / total_packets)
        end_byte = round(flow.size_bytes * end_pkt / total_packets)
        byte_count = max(1, end_byte - start_byte)
        chunks.append(
            {
                "seq": seq,
                "bytes": byte_count,
                "packets": pkt_count,
                "kind": "chunk",
                "offset_bytes": start_byte,
            }
        )
    return chunks


def _units_for_flow(flow: Any, cfg: SimulationConfig) -> List[Dict[str, Any]]:
    mode = cfg.strategy.get("mode", "flow_hash")
    if mode == "chunk_spray":
        chunk_bytes = int(cfg.strategy.get("chunk_bytes", 65536))
        return _packet_chunks(flow, chunk_bytes)

    threshold = int(cfg.strategy.get("elephant_threshold_bytes", 5_000_000))
    if mode == "elephant_aware" and flow.size_bytes > threshold:
        detect_bytes = min(flow.size_bytes, threshold)
        detect_packets = max(1, round(flow.packet_count * detect_bytes / flow.size_bytes))
        detect_packets = min(flow.packet_count - 1, detect_packets) if flow.packet_count > 1 else 1
        return [
            {
                "seq": 0,
                "bytes": detect_bytes,
                "packets": detect_packets,
                "kind": "hash",
                "offset_bytes": 0,
            },
            {
                "seq": 1,
                "bytes": flow.size_bytes - detect_bytes,
                "packets": flow.packet_count - detect_packets,
                "kind": "elephant",
                "offset_bytes": detect_bytes,
            },
        ]

    return [
        {
            "seq": 0,
            "bytes": flow.size_bytes,
            "packets": flow.packet_count,
            "kind": "flow",
            "offset_bytes": 0,
        }
    ]


def _new_pair_entry(prev_node: int, node_id: int, topo: Topology) -> Dict[str, Any]:
    a = topo.node_by_id[prev_node]
    b = topo.node_by_id[node_id]
    key = f"{prev_node}>{node_id}"
    return {
        "pair_key": key,
        "upstream_node": prev_node,
        "downstream_node": node_id,
        "upstream_name": a.name,
        "downstream_name": b.name,
        "upstream_tier": a.tier,
        "downstream_tier": b.tier,
        "tier_pair": f"T{a.tier}->T{b.tier}",
        "bytes": 0,
        "records": 0,
        "upstream_egresses": {},
        "index_matrix": {},
    }


def _update_pair_stats(
    pairs: Dict[str, Dict[str, Any]],
    topo: Topology,
    prev_decision: Dict[str, Any],
    cur_decision: Dict[str, Any],
    unit: Dict[str, Any],
) -> None:
    key = f"{prev_decision['node_id']}>{cur_decision['node_id']}"
    pair = pairs.get(key)
    if pair is None:
        pair = _new_pair_entry(prev_decision["node_id"], cur_decision["node_id"], topo)
        pairs[key] = pair

    amount = int(unit["bytes"])
    pair["bytes"] += amount
    pair["records"] += 1

    up_key = prev_decision["egress_key"]
    up = pair["upstream_egresses"].get(up_key)
    if up is None:
        up = {
            "egress_key": up_key,
            "upstream_node": prev_decision["node_id"],
            "selected_index": prev_decision["selected_index"],
            "group_size": prev_decision["group_size"],
            "selection_method": prev_decision["method"],
            "bytes": 0,
            "records": 0,
            "downstream_egresses": {},
            "downstream_groups": {},
        }
        pair["upstream_egresses"][up_key] = up
    up["bytes"] += amount
    up["records"] += 1

    down_key = cur_decision["egress_key"]
    down = up["downstream_egresses"].get(down_key)
    if down is None:
        down = {
            "egress_key": down_key,
            "selected_index": cur_decision["selected_index"],
            "group_size": cur_decision["group_size"],
            "selection_method": cur_decision["method"],
            "bytes": 0,
            "records": 0,
        }
        up["downstream_egresses"][down_key] = down
    down["bytes"] += amount
    down["records"] += 1

    group_key = cur_decision.get("group_key") or down_key
    dg = up["downstream_groups"].get(group_key)
    if dg is None:
        dg = {
            "group_key": group_key,
            "group_size": cur_decision["group_size"],
            "bytes": 0,
            "records": 0,
            "egresses": {},
        }
        up["downstream_groups"][group_key] = dg
    dg["bytes"] += amount
    dg["records"] += 1
    member = dg["egresses"].get(down_key)
    if member is None:
        member = {"egress_key": down_key, "bytes": 0, "records": 0}
        dg["egresses"][down_key] = member
    member["bytes"] += amount
    member["records"] += 1

    matrix_key = f"{prev_decision['selected_index']}:{cur_decision['selected_index']}"
    cell = pair["index_matrix"].get(matrix_key)
    if cell is None:
        cell = {
            "upstream_index": prev_decision["selected_index"],
            "downstream_index": cur_decision["selected_index"],
            "upstream_group_size": prev_decision["group_size"],
            "downstream_group_size": cur_decision["group_size"],
            "bytes": 0,
            "records": 0,
        }
        pair["index_matrix"][matrix_key] = cell
    cell["bytes"] += amount
    cell["records"] += 1


def run_forward(
    config: Optional[SimulationConfig | Dict[str, Any]] = None,
    topology: Optional[Topology] = None,
    flows: Optional[List[Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Run hop-by-hop forwarding.

    Returns a JSON-friendly public report and an internal maps object used by
    diagnostics.  The internal object contains flow-to-link attribution.
    """
    cfg = config if isinstance(config, SimulationConfig) else SimulationConfig.from_dict(config)
    if topology is None:
        topology = generate_topology(TopologyConfig.from_dict(cfg.topology))
    if flows is None:
        flows = generate_traffic(TrafficConfig.from_dict(cfg.traffic), topology)

    settings = _resolved_switch_settings(topology, cfg)
    window_ms = float(cfg.simulation.get("window_ms", 100.0))
    window_s = max(1e-6, window_ms / 1000.0)
    collect_flow_links = bool(cfg.options.get("collect_flow_links", True))
    collect_chunk_paths = bool(
        cfg.options.get("collect_chunk_paths", cfg.strategy.get("mode") == "chunk_spray")
    )

    distances_cache: Dict[int, List[int]] = {}
    dir_stats: Dict[str, Dict[str, Any]] = {}
    dir_meta: Dict[str, Dict[str, Any]] = {}
    node_views: Dict[int, Dict[str, Any]] = {
        n.id: {"node_id": n.id, "node_name": n.name, "tier": n.tier, "egresses": {}}
        for n in topology.nodes
        if n.kind == "switch"
    }
    pair_stats: Dict[str, Dict[str, Any]] = {}
    link_flows: Dict[str, Dict[int, int]] = {}
    chunk_paths: Dict[int, List[Dict[str, Any]]] = {}
    demand: Dict[Tuple[int, int], float] = {}

    def ensure_dir(dkey: str, link: Any, from_id: int, to_id: int) -> Dict[str, Any]:
        st = dir_stats.get(dkey)
        if st is None:
            st = {
                "dkey": dkey,
                "link_id": link.id,
                "link_index": link.index,
                "a": link.a,
                "b": link.b,
                "from": from_id,
                "to": to_id,
                "capacity_gbps": link.capacity_gbps,
                "bytes": 0,
                "packets": 0,
                "records": 0,
                "flow_ids": set(),
            }
            dir_stats[dkey] = st
            dir_meta[dkey] = {"link_index": link.index, "from": from_id, "to": to_id}
        return st

    def record_node_egress(
        node_id: int,
        egress_key: str,
        upstream_key: str,
        unit: Dict[str, Any],
        selected_index: int,
        group_size: int,
        method: str,
        flow_id: int,
    ) -> None:
        view = node_views[node_id]
        eg = view["egresses"].get(egress_key)
        if eg is None:
            eg = {
                "egress_key": egress_key,
                "selected_index": selected_index,
                "group_size": group_size,
                "selection_method": method,
                "bytes": 0,
                "packets": 0,
                "records": 0,
                "flow_ids": set(),
                "sources": {},
            }
            view["egresses"][egress_key] = eg
        eg["bytes"] += unit["bytes"]
        eg["packets"] += unit["packets"]
        eg["records"] += 1
        eg["flow_ids"].add(flow_id)

        src = eg["sources"].get(upstream_key)
        if src is None:
            src = {
                "upstream_egress": upstream_key,
                "bytes": 0,
                "packets": 0,
                "records": 0,
            }
            eg["sources"][upstream_key] = src
        src["bytes"] += unit["bytes"]
        src["packets"] += unit["packets"]
        src["records"] += 1

    for flow in flows:
        demand[(flow.src_access, flow.dst_access)] = (
            demand.get((flow.src_access, flow.dst_access), 0.0) + flow.size_bytes
        )
        dst_access = flow.dst_access
        if dst_access not in distances_cache:
            distances_cache[dst_access] = topology.bfs_distances(dst_access)
        distances = distances_cache[dst_access]

        if collect_chunk_paths and cfg.strategy.get("mode") == "chunk_spray":
            chunk_paths[flow.id] = []

        for unit in _units_for_flow(flow, cfg):
            current = flow.src_access
            prev_decision: Optional[Dict[str, Any]] = None
            injection_offset_us = (
                unit.get("offset_bytes", 0) * 8.0 / max(0.1, flow.nic_gbps) / 1000.0
            )
            path_dkeys: List[str] = []

            while True:
                if current == dst_access:
                    host_key = f"host:{flow.dst_host}"
                    upstream_key = (
                        prev_decision["egress_key"]
                        if prev_decision
                        else f"host:{flow.src_host}"
                    )
                    record_node_egress(
                        current,
                        host_key,
                        upstream_key,
                        unit,
                        0,
                        1,
                        "host_port",
                        flow.id,
                    )
                    if prev_decision is not None:
                        final_decision = {
                            "node_id": current,
                            "selected_index": 0,
                            "group_size": 1,
                            "egress_key": host_key,
                            "method": "host_port",
                        }
                        # The previous switch-to-ToR choice is already recorded
                        # at the previous node; no additional hash pair needed.
                        _ = final_decision
                    break

                group = _active_group(
                    topology, current, dst_access, distances, settings
                )
                if not group:
                    raise RuntimeError(
                        f"no ECMP next hop from node {current} to access {dst_access}"
                    )
                group_dkeys = [
                    f"{topology.links[link_idx].id}:{current}>{next_id}"
                    for next_id, link_idx in group
                ]
                group_key = "|".join(group_dkeys)

                sw_cfg = settings[current]
                method = "hash"
                if unit.get("kind") == "elephant" and cfg.strategy.get("mode") == "elephant_aware":
                    method = "elephant_schedule"
                    # Greedy least-loaded active egress.  Ties prefer stable
                    # candidate order, making runs reproducible.
                    selected_index = min(
                        range(len(group)),
                        key=lambda i: dir_stats.get(
                            f"{topology.links[group[i][1]].id}:{current}>{group[i][0]}",
                            {"bytes": 0},
                        )["bytes"],
                    )
                else:
                    hash_values = dict(flow.header())
                    hash_fields = list(sw_cfg["fields"])
                    if cfg.strategy.get("mode") == "chunk_spray":
                        if "chunk_id" not in hash_fields:
                            hash_fields.append("chunk_id")
                        hash_values["chunk_id"] = int(unit["seq"])
                    selected_index = select_egress_index(
                        hash_values,
                        len(group),
                        hash_fields,
                        sw_cfg["seed"],
                        sw_cfg["algorithm"],
                    )

                next_id, link_idx = group[selected_index]
                link = topology.links[link_idx]
                dkey = f"{link.id}:{current}>{next_id}"
                st = ensure_dir(dkey, link, current, next_id)
                st["bytes"] += unit["bytes"]
                st["packets"] += unit["packets"]
                st["records"] += 1
                st["flow_ids"].add(flow.id)

                upstream_key = (
                    prev_decision["egress_key"]
                    if prev_decision is not None
                    else f"host:{flow.src_host}"
                )
                record_node_egress(
                    current,
                    dkey,
                    upstream_key,
                    unit,
                    selected_index,
                    len(group),
                    method,
                    flow.id,
                )

                if collect_flow_links:
                    bucket = link_flows.get(dkey)
                    if bucket is None:
                        bucket = {}
                        link_flows[dkey] = bucket
                    bucket[flow.id] = bucket.get(flow.id, 0) + int(unit["bytes"])

                cur_decision = {
                    "node_id": current,
                    "tier": topology.node_by_id[current].tier,
                    "selected_index": selected_index,
                    "group_size": len(group),
                    "group_key": group_key,
                    "egress_key": dkey,
                    "method": method,
                    "settings_signature": (
                        sw_cfg["algorithm"],
                        tuple(sw_cfg["fields"]),
                        sw_cfg["seed"],
                    ),
                }
                if prev_decision is not None:
                    _update_pair_stats(
                        pair_stats, topology, prev_decision, cur_decision, unit
                    )

                path_dkeys.append(dkey)
                prev_decision = cur_decision
                current = next_id

            if collect_chunk_paths and cfg.strategy.get("mode") == "chunk_spray":
                chunk_paths[flow.id].append(
                    {
                        "seq": int(unit["seq"]),
                        "bytes": int(unit["bytes"]),
                        "packets": int(unit["packets"]),
                        "injection_us": injection_offset_us,
                        "path": path_dkeys,
                    }
                )

    predicted_bytes = ideal_directional_loads(topology, demand, settings)

    link_loads: List[Dict[str, Any]] = []
    actual_util_vector: List[float] = []
    predicted_util_vector: List[float] = []
    actual_bytes_vector: List[float] = []
    predicted_bytes_vector: List[float] = []

    for link in topology.fabric_links:
        ab = f"{link.id}:{link.a}>{link.b}"
        ba = f"{link.id}:{link.b}>{link.a}"
        cap_bps = link.capacity_gbps * 1e9

        def direction_view(dkey: str) -> Dict[str, Any]:
            st = dir_stats.get(dkey)
            actual_b = float(st["bytes"]) if st else 0.0
            pred_b = float(predicted_bytes.get(dkey, 0.0))
            actual_util = actual_b * 8.0 / cap_bps / window_s
            pred_util = pred_b * 8.0 / cap_bps / window_s
            return {
                "dkey": dkey,
                "bytes": actual_b,
                "packets": int(st["packets"]) if st else 0,
                "records": int(st["records"]) if st else 0,
                "flow_count": len(st["flow_ids"]) if st else 0,
                "utilization": actual_util,
                "predicted_bytes": pred_b,
                "predicted_utilization": pred_util,
                "capacity_gbps": link.capacity_gbps,
            }

        v_ab = direction_view(ab)
        v_ba = direction_view(ba)
        actual_util_vector.extend([v_ab["utilization"], v_ba["utilization"]])
        predicted_util_vector.extend(
            [v_ab["predicted_utilization"], v_ba["predicted_utilization"]]
        )
        actual_bytes_vector.extend([v_ab["bytes"], v_ba["bytes"]])
        predicted_bytes_vector.extend([v_ab["predicted_bytes"], v_ba["predicted_bytes"]])

        link_loads.append(
            {
                "link_id": link.id,
                "link_index": link.index,
                "a": link.a,
                "b": link.b,
                "capacity_gbps": link.capacity_gbps,
                "delay_us": link.delay_us,
                "ab": v_ab,
                "ba": v_ba,
                "bytes_total": v_ab["bytes"] + v_ba["bytes"],
                "utilization": max(v_ab["utilization"], v_ba["utilization"]),
                "predicted_utilization": max(
                    v_ab["predicted_utilization"], v_ba["predicted_utilization"]
                ),
            }
        )

    actual_stats = distribution_stats(actual_util_vector)
    predicted_stats = distribution_stats(predicted_util_vector)
    physical_actual_vector = [lk["utilization"] for lk in link_loads]
    physical_pred_vector = [lk["predicted_utilization"] for lk in link_loads]
    physical_stats = distribution_stats(physical_actual_vector)
    physical_predicted_stats = distribution_stats(physical_pred_vector)
    prediction_metrics = {
        "rmse_utilization": rmse(actual_util_vector, predicted_util_vector),
        "mae_utilization": mae(actual_util_vector, predicted_util_vector),
        "pearson_utilization": pearson(actual_util_vector, predicted_util_vector),
        "physical_rmse_utilization": rmse(
            physical_actual_vector, physical_pred_vector
        ),
        "physical_mae_utilization": mae(
            physical_actual_vector, physical_pred_vector
        ),
        "physical_pearson_utilization": pearson(
            physical_actual_vector, physical_pred_vector
        ),
        "actual": actual_stats,
        "ideal_predicted": predicted_stats,
        "physical_actual": physical_stats,
        "physical_predicted": physical_predicted_stats,
        "physical_max_direction": physical_stats,
        "note": "Prediction is ideal equal-weight ECMP splitting through the shortest-path DAG.",
    }

    reorder = _calculate_reorder(topology, cfg, dir_stats, window_s, chunk_paths)

    # Public JSON-safe node views.
    node_views_public: List[Dict[str, Any]] = []
    for nid, view in node_views.items():
        # Include unused fabric egresses so the UI can show zero-load ports.
        for neighbor_id, link_idx in topology.fabric_adj.get(nid, []):
            link = topology.links[link_idx]
            ekey = f"{link.id}:{nid}>{neighbor_id}"
            if ekey not in view["egresses"]:
                view["egresses"][ekey] = {
                    "egress_key": ekey,
                    "selected_index": -1,
                    "group_size": 0,
                    "selection_method": "unused",
                    "bytes": 0,
                    "packets": 0,
                    "records": 0,
                    "flow_ids": set(),
                    "sources": {},
                }

        egresses = []
        for ekey, eg in view["egresses"].items():
            sources = sorted(
                (
                    {
                        "upstream_egress": s["upstream_egress"],
                        "bytes": s["bytes"],
                        "packets": s["packets"],
                        "records": s["records"],
                        "byte_share": s["bytes"] / eg["bytes"] if eg["bytes"] else 0.0,
                    }
                    for s in eg["sources"].values()
                ),
                key=lambda x: x["bytes"],
                reverse=True,
            )
            egresses.append(
                {
                    "egress_key": ekey,
                    "selected_index": eg["selected_index"],
                    "group_size": eg["group_size"],
                    "selection_method": eg["selection_method"],
                    "bytes": eg["bytes"],
                    "packets": eg["packets"],
                    "records": eg["records"],
                    "flow_count": len(eg["flow_ids"]),
                    "sources": sources,
                }
            )
        egresses.sort(key=lambda x: x["bytes"], reverse=True)
        node_views_public.append(
            {
                **{k: v for k, v in view.items() if k != "egresses"},
                "switch_config": settings.get(nid),
                "egresses": egresses,
            }
        )
    node_views_public.sort(key=lambda x: x["node_id"])

    pair_public = list(pair_stats.values())

    report: Dict[str, Any] = {
        "ok": True,
        "config": {
            "topology": cfg.topology,
            "traffic": cfg.traffic,
            "hash": {
                "algorithm": settings[topology.tier_nodes(0)[0].id]["algorithm"]
                if topology.tier_nodes(0)
                else None,
                "fields": cfg.hash.get("fields", DEFAULT_FIELDS),
                "seed_mode": cfg.hash.get("seed_mode", "same"),
                "seed": int(cfg.hash.get("seed", 1)),
                "ecmp_paths": int(cfg.hash.get("ecmp_paths", 0) or 0),
            },
            "strategy": cfg.strategy,
            "simulation": {"window_ms": window_ms},
        },
        "topology": topology.to_dict(),
        "traffic_summary": traffic_summary(flows),
        "summary": {
            "switch_count": topology.switch_count,
            "link_count": len(topology.fabric_links),
            "flow_count": len(flows),
            "forwarding_records": sum(s["records"] for s in dir_stats.values()),
            "window_ms": window_ms,
            "total_payload_bytes": sum(f.size_bytes for f in flows),
            "total_directional_bytes": sum(s["bytes"] for s in dir_stats.values()),
            "mode": cfg.strategy.get("mode", "flow_hash"),
        },
        "link_loads": link_loads,
        "prediction": prediction_metrics,
        "node_views": node_views_public,
        "pair_stats": pair_public,
        "reorder": reorder,
        "switch_configs": list(settings.values()),
    }

    internal = {
        "config": cfg,
        "dir_stats": dir_stats,
        "link_flows": link_flows,
        "demand": demand,
        "settings": settings,
        "flows": flows,
        "topology": topology,
        "distances_cache": distances_cache,
    }
    return report, internal


def _direction_latency_us(
    topology: Topology,
    dkey: str,
    st: Optional[Dict[str, Any]],
    window_s: float,
    queue_factor: float = 2.0,
) -> float:
    # dkey example: L7:36>40
    link_id = dkey.split(":", 1)[0]
    link = next((lk for lk in topology.links if lk.id == link_id), None)
    if link is None:
        return 0.0
    base = float(link.delay_us)
    if st is None:
        return base
    util = st["bytes"] * 8.0 / (link.capacity_gbps * 1e9) / window_s
    rho = min(0.995, max(0.0, util))
    # Average packet service time in microseconds, then a simple M/G/1-like
    # queue term.  This is intentionally transparent and configurable.
    avg_packet_bytes = 1400.0
    service_us = avg_packet_bytes * 8.0 / (link.capacity_gbps * 1000.0)
    queue_us = service_us * rho / max(0.005, 1.0 - rho) * queue_factor
    return base + queue_us


def _calculate_reorder(
    topology: Topology,
    cfg: SimulationConfig,
    dir_stats: Dict[str, Dict[str, Any]],
    window_s: float,
    chunk_paths: Dict[int, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    if cfg.strategy.get("mode") != "chunk_spray" or not chunk_paths:
        return {
            "enabled": False,
            "out_of_order_packets": 0,
            "late_packets": 0,
            "out_of_order_flows": 0,
            "sprayed_chunks": 0,
            "note": "Reorder calculation is enabled for chunk_spray runs.",
        }

    queue_factor = float(cfg.simulation.get("queue_factor", 2.0))
    total_ooo_packets = 0
    total_late_packets = 0
    ooo_flows = 0
    sprayed_chunks = 0
    delay_spreads: List[float] = []

    for flow_id, chunks in chunk_paths.items():
        if len(chunks) <= 1:
            continue
        sprayed_chunks += len(chunks)
        arrivals: List[Tuple[float, int, int]] = []
        path_latencies: List[float] = []
        for ch in chunks:
            latency = sum(
                _direction_latency_us(topology, dk, dir_stats.get(dk), window_s, queue_factor)
                for dk in ch["path"]
            )
            path_latencies.append(latency)
            arrivals.append((ch["injection_us"] + latency, ch["seq"], ch["packets"]))

        if path_latencies:
            delay_spreads.append(max(path_latencies) - min(path_latencies))

        # "OFO" packets: arrivals whose sequence is beyond the receiver's next
        # expected sequence.  This matches common out-of-order queue counters.
        by_seq = {seq: packets for _arr, seq, packets in arrivals}
        arrived: set[int] = set()
        expected = 0
        flow_ooo = 0
        for arr, seq, packets in sorted(arrivals, key=lambda x: (x[0], x[1])):
            arrived.add(seq)
            if seq == expected:
                expected += 1
                while expected in arrived:
                    expected += 1
            else:
                flow_ooo += packets
        total_ooo_packets += flow_ooo
        if flow_ooo > 0:
            ooo_flows += 1

        # Late packets: a lower-sequence chunk overtaken by any later chunk.
        arr_by_seq = {seq: arr for arr, seq, _p in arrivals}
        late = 0
        min_later = math.inf
        for seq in sorted(arr_by_seq.keys(), reverse=True):
            arr = arr_by_seq[seq]
            if arr > min_later:
                late += by_seq[seq]
            min_later = min(min_later, arr)
        total_late_packets += late

    total_packets = sum(
        ch["packets"] for chunks in chunk_paths.values() for ch in chunks
    )
    return {
        "enabled": True,
        "out_of_order_packets": total_ooo_packets,
        "late_packets": total_late_packets,
        "out_of_order_flows": ooo_flows,
        "affected_flow_count": ooo_flows,
        "sprayed_chunks": sprayed_chunks,
        "simulated_packets": total_packets,
        "out_of_order_packet_rate": total_ooo_packets / total_packets if total_packets else 0.0,
        "late_packet_rate": total_late_packets / total_packets if total_packets else 0.0,
        "out_of_order_flow_rate": ooo_flows / len(chunk_paths) if chunk_paths else 0.0,
        "mean_path_delay_spread_us": sum(delay_spreads) / len(delay_spreads)
        if delay_spreads
        else 0.0,
        "max_path_delay_spread_us": max(delay_spreads) if delay_spreads else 0.0,
        "metric_definition": (
            "out_of_order_packets counts packets arriving while an earlier chunk "
            "is missing; late_packets counts packets in chunks overtaken by a later chunk."
        ),
    }


def run_simulation(
    config: Optional[SimulationConfig | Dict[str, Any]] = None,
    topology: Optional[Topology] = None,
    flows: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """Convenience entry point: forward traffic and attach diagnosis."""
    from .diagnose import diagnose

    report, internal = run_forward(config, topology, flows)
    report["diagnosis"] = diagnose(report, internal)
    return report

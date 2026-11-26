from __future__ import annotations

import math
import random
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from .topology import Topology


TRAFFIC_PROFILES = (
    "many_small",
    "elephant_mice",
    "concentrated_dests",
    "mixed",
)


@dataclass
class TrafficConfig:
    profile: str = "elephant_mice"
    flow_count: Optional[int] = None
    seed: int = 7
    # Fraction of flows/bytes deliberately aimed at a tiny destination set.
    concentration_share: float = 0.8
    concentration_targets: int = 4
    different_access_probability: float = 0.95
    mss_bytes: int = 1400
    # Optional global scale applied to sampled flow byte sizes.
    size_scale: float = 1.0

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "TrafficConfig":
        data = dict(data or {})
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Flow:
    id: int
    src_host: str
    dst_host: str
    src_access: int
    dst_access: int
    src_ip: str
    dst_ip: str
    src_port: int
    dst_port: int
    protocol: int
    size_bytes: int
    packet_count: int
    size_class: str
    start_us: float = 0.0
    nic_gbps: float = 10.0
    attributes: Dict[str, Any] = field(default_factory=dict)

    def header(self) -> Dict[str, Any]:
        return {
            "src_ip": self.src_ip,
            "dst_ip": self.dst_ip,
            "src_port": self.src_port,
            "dst_port": self.dst_port,
            "protocol": self.protocol,
        }


def _clip_int(value: float, low: int, high: int) -> int:
    return int(max(low, min(high, round(value))))


def _sample_size(rng: random.Random, profile: str) -> tuple[int, str]:
    r = rng.random()

    if profile == "many_small":
        if r < 0.72:
            # Query/ACK-like tiny flows.
            size = rng.lognormvariate(math.log(9_000), 0.75)
            return _clip_int(size, 1_200, 120_000), "mouse"
        if r < 0.94:
            size = rng.lognormvariate(math.log(90_000), 0.95)
            return _clip_int(size, 20_000, 1_500_000), "mouse"
        size = rng.lognormvariate(math.log(900_000), 0.75)
        return _clip_int(size, 200_000, 8_000_000), "medium"

    if profile == "concentrated_dests":
        # Still mostly small, with enough medium/long transfers to load links.
        if r < 0.62:
            size = rng.lognormvariate(math.log(12_000), 0.85)
            return _clip_int(size, 1_200, 180_000), "mouse"
        if r < 0.9:
            size = rng.lognormvariate(math.log(180_000), 1.0)
            return _clip_int(size, 30_000, 4_000_000), "medium"
        size = rng.lognormvariate(math.log(8_000_000), 1.05)
        return _clip_int(size, 1_000_000, 120_000_000), "elephant"

    # elephant_mice and mixed use the same datacenter-like mixture: most flows
    # are mice, a few elephants contribute a large share of bytes.
    if r < 0.70:
        size = rng.lognormvariate(math.log(12_000), 0.85)
        return _clip_int(size, 1_200, 200_000), "mouse"
    if r < 0.93:
        size = rng.lognormvariate(math.log(250_000), 1.05)
        return _clip_int(size, 30_000, 5_000_000), "medium"
    if r < 0.985:
        size = rng.lognormvariate(math.log(12_000_000), 1.0)
        return _clip_int(size, 2_000_000, 90_000_000), "elephant"
    # Very rare long flow.
    size = rng.paretovariate(1.35) * 8_000_000
    return _clip_int(size, 20_000_000, 220_000_000), "elephant"


def _default_flow_count(topo: "Topology") -> int:
    preset = topo.config.preset
    return {
        "demo": 600,
        "small": 3_000,
        "medium": 5_000,
        "large": 8_000,
        "xlarge": 12_000,
    }.get(preset, 4_000)


def generate_traffic(
    config: Optional[TrafficConfig | Dict[str, Any]] = None,
    topology: Optional["Topology"] = None,
) -> List[Flow]:
    if config is None:
        config = TrafficConfig()
    elif isinstance(config, dict):
        config = TrafficConfig.from_dict(config)
    if topology is None:
        from .topology import generate_topology

        topology = generate_topology()

    rng = random.Random(config.seed)
    hosts = topology.hosts
    if len(hosts) < 2:
        raise ValueError("topology needs at least two hosts to generate traffic")

    count = int(config.flow_count or _default_flow_count(topology))
    count = max(1, count)

    # A small set of popular destination IPs, independent of topology size.
    target_count = max(1, min(int(config.concentration_targets), len(hosts) - 1))
    popular = rng.sample(hosts, target_count)
    popular_ids = {h.id for h in popular}

    service_ports = [443, 443, 443, 80, 8080, 8443, 6379, 3306, 9092, 53]
    flows: List[Flow] = []

    for fid in range(count):
        src = rng.choice(hosts)

        concentrated = (
            config.profile == "concentrated_dests"
            and rng.random() < float(config.concentration_share)
        )
        if concentrated:
            dst = rng.choice(popular)
            # Avoid self-traffic when the popular set happens to include src.
            if dst.id == src.id:
                dst = popular[0] if popular[0].id != src.id else rng.choice(hosts)
        else:
            # Prefer a different ToR so traffic exercises all three tiers.
            if rng.random() < config.different_access_probability:
                candidates = [h for h in hosts if h.access_id != src.access_id]
                dst = rng.choice(candidates) if candidates else rng.choice(hosts)
            else:
                dst = rng.choice(hosts)

        size, size_class = _sample_size(rng, config.profile)
        size = max(1, int(size * max(0.01, config.size_scale)))
        packet_count = max(1, math.ceil(size / max(64, config.mss_bytes)))

        protocol = 6 if rng.random() < 0.88 else 17
        src_port = rng.randint(1024, 65535)
        dst_port = rng.choice(service_ports)
        if protocol == 17 and dst_port in (3306, 9092):
            dst_port = 53

        # Spread flow starts across a nominal one-second batch.  Reordering
        # calculations use per-flow chunk serialization, not cross-flow starts.
        start_us = rng.random() * 1_000_000.0
        nic = src.nic_gbps

        flows.append(
            Flow(
                id=fid,
                src_host=src.id,
                dst_host=dst.id,
                src_access=src.access_id,
                dst_access=dst.access_id,
                src_ip=src.ip,
                dst_ip=dst.ip,
                src_port=src_port,
                dst_port=dst_port,
                protocol=protocol,
                size_bytes=size,
                packet_count=packet_count,
                size_class=size_class,
                start_us=start_us,
                nic_gbps=nic,
                attributes={
                    "popular_destination": dst.id in popular_ids,
                    "concentrated": concentrated,
                },
            )
        )

    return flows


def traffic_summary(flows: List[Flow]) -> Dict[str, Any]:
    total_bytes = sum(f.size_bytes for f in flows)
    total_packets = sum(f.packet_count for f in flows)
    sorted_bytes = sorted((f.size_bytes for f in flows), reverse=True)

    def share(top_n: int) -> float:
        if not sorted_bytes or total_bytes == 0:
            return 0.0
        return sum(sorted_bytes[:top_n]) / total_bytes

    elephant_bytes = sum(f.size_bytes for f in flows if f.size_class == "elephant")
    elephant_count = sum(1 for f in flows if f.size_class == "elephant")
    dst_bytes: Dict[str, int] = {}
    dst_ip_bytes: Dict[str, int] = {}
    for f in flows:
        dst_bytes[f.dst_host] = dst_bytes.get(f.dst_host, 0) + f.size_bytes
        dst_ip_bytes[f.dst_ip] = dst_ip_bytes.get(f.dst_ip, 0) + f.size_bytes
    top_dst_share = max(dst_bytes.values()) / total_bytes if dst_bytes and total_bytes else 0
    top4_dst_share = (
        sum(sorted(dst_bytes.values(), reverse=True)[:4]) / total_bytes
        if dst_bytes and total_bytes
        else 0.0
    )
    top4_ip_share = (
        sum(sorted(dst_ip_bytes.values(), reverse=True)[:4]) / total_bytes
        if dst_ip_bytes and total_bytes
        else 0.0
    )

    return {
        "flow_count": len(flows),
        "total_bytes": total_bytes,
        "total_packets": total_packets,
        "elephant_count": elephant_count,
        "elephant_byte_share": elephant_bytes / total_bytes if total_bytes else 0,
        "top1_flow_byte_share": share(1),
        "top5_flow_byte_share": share(5),
        "top10_flow_byte_share": share(10),
        "top1pct_flow_byte_share": share(max(1, len(flows) // 100)),
        "top_destination_share": top_dst_share,
        "top4_destination_share": top4_dst_share,
        "top4_ip_share": top4_ip_share,
        "median_flow_bytes": sorted_bytes[len(sorted_bytes) // 2] if sorted_bytes else 0,
        "max_flow_bytes": sorted_bytes[0] if sorted_bytes else 0,
    }

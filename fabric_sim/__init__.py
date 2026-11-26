"""Multi-stage switch fabric simulation and hash-polarization diagnostics."""

from .hashing import HASH_FIELDS, hash_value, select_egress_index
from .topology import TopologyConfig, generate_topology
from .traffic import TrafficConfig, generate_traffic
from .engine import SimulationConfig, run_simulation
from .diagnose import diagnose
from .recommend import recommend_configuration

__all__ = [
    "HASH_FIELDS",
    "hash_value",
    "select_egress_index",
    "TopologyConfig",
    "generate_topology",
    "TrafficConfig",
    "generate_traffic",
    "SimulationConfig",
    "run_simulation",
    "diagnose",
    "recommend_configuration",
]

__version__ = "0.1.0"

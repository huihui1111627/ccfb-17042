from fabric_sim.diagnose import analyze_polarization, diagnose
from fabric_sim.engine import run_forward, run_simulation
from fabric_sim.hashing import select_egress_index
from fabric_sim.recommend import recommend_configuration
from fabric_sim.remediate import evaluate_remediations
from fabric_sim.topology import TOPOLOGY_PRESETS, generate_topology
from fabric_sim.traffic import generate_traffic


def test_topology_presets_connected_and_sized():
    for preset, dims in TOPOLOGY_PRESETS.items():
        topo = generate_topology({"preset": preset, "seed": 1})
        assert topo.switch_count == (
            dims["access_count"] + dims["agg_count"] + dims["core_count"]
        )
        access = topo.tier_nodes(0)[0].id
        dist = topo.bfs_distances(access)
        assert all(dist[n.id] >= 0 for n in topo.nodes if n.kind == "switch")
        assert len(topo.fabric_links) > 0


def test_same_seed_equal_groups_align_but_node_seeds_spread():
    fields = ["src_ip", "dst_ip", "src_port", "dst_port", "protocol"]
    header = {
        "src_ip": "10.0.0.1",
        "dst_ip": "10.0.1.2",
        "src_port": 12345,
        "dst_port": 443,
        "protocol": 6,
    }
    assert select_egress_index(header, 4, fields, 9, "crc32") == select_egress_index(
        header, 4, fields, 9, "crc32"
    )

    # Across many tuples, distinct node seeds should not leave a two-member
    # group pinned to one member.
    counts = [0, 0]
    for i in range(400):
        h = dict(header, src_port=10000 + i, dst_ip=f"10.0.{i % 20}.{i % 250 + 1}")
        counts[select_egress_index(h, 2, fields, 1000 + i % 7, "sha256_64")] += 1
    assert min(counts) > 100


def test_baseline_forwards_and_prediction_matches_total():
    payload = {
        "topology": {"preset": "demo"},
        "traffic": {"profile": "many_small", "flow_count": 300, "seed": 2},
        "hash": {"seed_mode": "same", "seed": 9, "ecmp_paths": 2},
        "simulation": {"window_ms": 100},
    }
    report = run_simulation(payload)
    assert report["ok"]
    assert report["summary"]["flow_count"] == 300
    assert len(report["link_loads"]) > 0
    assert report["diagnosis"]["balance"]["cv"] >= 0

    # Ideal prediction and actual forwarding expose the same demand total up
    # to the model's equal-cost path accounting.
    actual = sum(lk["ab"]["bytes"] + lk["ba"]["bytes"] for lk in report["link_loads"])
    predicted = sum(
        lk["ab"]["predicted_bytes"] + lk["ba"]["predicted_bytes"]
        for lk in report["link_loads"]
    )
    assert actual > 0
    assert abs(predicted - actual) / actual < 0.02


def test_strong_polarization_is_detected_and_localized():
    payload = {
        "topology": {"preset": "small", "seed": 42},
        "traffic": {"profile": "many_small", "flow_count": 2500, "seed": 4},
        "hash": {"algorithm": "crc32", "seed_mode": "same", "seed": 9, "ecmp_paths": 4},
    }
    report, internal = run_forward(payload)
    pol = analyze_polarization(report)
    assert pol["detected"]
    assert pol["polarized_pair_count"] >= 1
    strongest = pol["strongest_pair"]
    assert strongest["polarization_score"] > 0.75
    assert strongest["within_ecmp_group_effective_egresses"] <= 1.3

    diagnosis = diagnose(report, internal, run_counterfactuals=False)
    assert diagnosis["polarization"]["detected"]


def test_chunk_spray_reorders_more_for_smaller_chunks():
    base = {
        "topology": {"preset": "small", "seed": 42},
        "traffic": {"profile": "elephant_mice", "flow_count": 900, "seed": 8},
        "hash": {"algorithm": "sha256_64", "seed_mode": "node", "ecmp_paths": 0},
        "simulation": {"window_ms": 100},
    }
    rates = {}
    for chunk in (65536, 16384, 4096):
        payload = {
            **base,
            "strategy": {"mode": "chunk_spray", "chunk_bytes": chunk},
        }
        report = run_simulation(payload)
        ro = report["reorder"]
        assert ro["enabled"]
        rates[chunk] = ro["out_of_order_packet_rate"]
    assert rates[4096] > rates[65536]


def test_evaluate_returns_all_real_variants():
    payload = {
        "topology": {"preset": "demo"},
        "traffic": {"profile": "elephant_mice", "flow_count": 180, "seed": 3},
        "hash": {"seed_mode": "same", "ecmp_paths": 2},
    }
    result = evaluate_remediations(payload)
    assert result["ok"]
    ids = {v["id"] for v in result["variants"]}
    assert "seed_level" in ids
    assert "seed_node" in ids
    assert any(v.startswith("fields_") for v in ids)
    assert any(v.startswith("elephant_") for v in ids)
    assert any(v.startswith("chunk_") for v in ids)
    for v in result["variants"]:
        assert "actual_histogram" in v
        assert "prediction" in v
        assert "reorder" in v


def test_recommend_covers_every_switch():
    payload = {
        "topology": {"preset": "demo"},
        "traffic": {"profile": "elephant_mice", "flow_count": 200, "seed": 5},
    }
    rec = recommend_configuration(payload)
    topo = generate_topology(payload["topology"])
    switch_ids = {str(n.id) for n in topo.nodes if n.kind == "switch"}
    assert set(rec["switch_configs"]) == switch_ids
    for cfg in rec["switch_configs"].values():
        assert cfg["algorithm"]
        assert len(cfg["fields"]) >= 1
        assert isinstance(cfg["seed"], int)
        assert cfg["ecmp_paths"] >= 1
    assert rec["expected_compact"]["balance"]["cv"] >= 0

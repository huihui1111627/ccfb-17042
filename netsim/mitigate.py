"""改法场景定义：每种改法都是一组真实的转发配置，交给 sim 真跑。"""
from __future__ import annotations

from .hashing import ALL_FIELDS, HashConfig
from .sim import SimOptions

# 每层不同的字段组合（字段子集+顺序都不同，哈希输入完全不同）
LEVEL_FIELDS = {
    "edge": ALL_FIELDS,
    "agg": ("dst_ip", "src_ip", "src_port"),
    "core": ("dst_port", "dst_ip", "proto", "src_port"),
}
LEVEL_SEEDS = {"edge": 101, "agg": 202, "core": 303}


def _layer(topo, sw):
    return topo.layer_of[sw]


def make_scenarios(topo):
    """返回 {场景名: (描述, SimOptions)}。"""
    base = HashConfig()  # crc16 / 五元组 / seed=0 / mod —— 现网常见默认

    def same(sw):
        return base

    def per_level_seed(sw):
        return HashConfig(seed=LEVEL_SEEDS[_layer(topo, sw)])

    def per_switch_seed(sw):
        return HashConfig(seed=topo.switches[sw]["index"] * 7919
                          + LEVEL_SEEDS[_layer(topo, sw)])

    def varied_fields(sw):
        return HashConfig(fields=LEVEL_FIELDS[_layer(topo, sw)],
                          seed=LEVEL_SEEDS[_layer(topo, sw)])

    def crc32_per_level(sw):
        return HashConfig(func="crc32", seed=LEVEL_SEEDS[_layer(topo, sw)])

    scenarios = {
        "baseline": ("基线：所有交换机 crc16/五元组/seed=0（现网默认）",
                     SimOptions(cfg_for=same)),
        "level-seed": ("改法1：每层不同种子（edge/agg/core 各一个）",
                       SimOptions(cfg_for=per_level_seed)),
        "switch-seed": ("改法1b：每台交换机不同种子",
                        SimOptions(cfg_for=per_switch_seed)),
        "varied-fields": ("改法2：每层用不同的哈希字段组合+不同种子",
                          SimOptions(cfg_for=varied_fields)),
        "crc32-level-seed": ("改法2b：换 crc32 + 每层不同种子",
                             SimOptions(cfg_for=crc32_per_level)),
        "elephant": ("改法3：大流(>=2MB)单独调度到最空闲出口，其余哈希",
                     SimOptions(cfg_for=same, elephant_threshold=2_000_000)),
        "flowlet": ("改法4：flowlet 切换路径（平均 128KB 一切换，选最空闲口）",
                    SimOptions(cfg_for=same, flowlet_size=128_000)),
        "flowlet-hash": ("改法4b：flowlet 加盐重哈希（不感知负载）",
                         SimOptions(cfg_for=same, flowlet_size=128_000,
                                    flowlet_mode="hash")),
    }
    return scenarios

# netsim — 多级交换网络 ECMP 哈希转发模拟与极化分析

复现并诊断三层交换网络（folded-Clos）里"扩了链路也没用"的负载不均问题：
每台交换机按报文字段做哈希选出口，哈希函数 / 参与字段 / 种子 / 等价路径数都可配置，
流量按真实五元组和流大小分布生成，逐跳转发，最后给出归因、改法对比和推荐配置。

纯 Python 3 标准库，无第三方依赖。

## 快速开始

```bash
# 中等拓扑（56 台交换机）+ 大流画像，跑全部改法场景 + 归因 + 推荐
python3 -m netsim --topo medium --profile elephant --out out_demo

# 打开报告（拓扑按负载着色，点交换机下钻）
open out_demo/report.html
```

## 功能对照

| 需求 | 实现 |
|---|---|
| 1. 找不均匀链路并归因 | `analysis.boundary_stats` 按边界统计利用率/max/mean/gini；`diagnose` 综合三类证据（拓扑对称性、级间哈希相关性、大流占比）+ 各改法实测改善幅度下结论 |
| 2. 说明哪两级之间选择相关 | `analysis.polarization`：在每台交换机上统计"来自上游出口 p 的流量分到本机哪几个出口"，按字节加权算 Cramér's V，并列出最差的（交换机， 上游出口）→ 用了几个出口、集中度 |
| 3. 评估改法 | `mitigate.py` 定义场景，每个都真跑转发：每层/每台不同种子、换哈希字段、大流单独调度（贪心最空闲口）、flowlet 切换（负载感知 / 加盐重哈希两种模式）；乱序报文单独统计（链路时延=传播+利用率相关排队，flowlet 后发先至即计乱序） |
| 4. 推荐每台交换机哈希配置 | `recommend.py` 分阶段搜索（哈希配置 → 叠大流调度 → 叠 flowlet），每个候选真跑转发，评分 = 最差 ECMP 边界 max/mean + 4×乱序占比 |
| 多种规模拓扑 | 预设 `small`(12台) / `medium`(56台) / `large`(208台) / `xl`(336台)，或 `--topo n_edge,n_agg,n_core,edge_up,agg_up[,hosts]` 自定义 |
| 流量画像 | `mice` 大量小流 / `elephant` 少数大流+小流 / `concentrated` 80% 集中少数目的地址 |
| 页面 | 自包含 `report.html`：SVG 拓扑按负载绿→黄→红着色，场景切换对比，点交换机看每个出口的上游来源构成 |

## 命令行

```
python3 -m netsim [--topo small|medium|large|xl|自定义] [--profile mice|elephant|concentrated]
                  [--flows N] [--seed S] [--out DIR] [--no-recommend] [--scenarios 子集]
```

输出：`results.json`（全部数据）+ `report.html`（可视化报告）。

## 模型要点与假设

- **极化机理**：五元组在网内不变，两级用同一哈希函数+种子时哈希值相同，`hash % N` 按同样规律再分一遍
  （N 为 2 的幂时，CRC 类哈希只换种子也只是端口置换，解不了极化——模拟能复现这一点）。
- **路由**：最短路。pod 内（共享 agg）2 跳，跨 pod 4 跳；edge/agg/core 各有 ECMP 决策点，
  `agg->edge` 是唯一下一跳（无 ECMP），其不均属于流量矩阵本身，评分时不计入哈希配置的责任。
- **利用率**：按全网平均 50% 利用率反推模拟时长；链路时延 = 2µs 传播 + 利用率×200µs 排队。
- **乱序**：flowlet 场景下，同一流相邻 flowlet 走不同时延路径，后发先至的 flowlet 全部报文计为乱序（MTU 1500，流速率 10Gbps）。
- **大流调度**：超过阈值的流在每台交换机贪心选当前累计字节最少的口（模拟集中式/本地式大流调度的效果上界）。

## 测试

```bash
python3 tests/test_netsim.py
```

覆盖：极化复现与缓解、拓扑对称性精确验证（Brandes 依赖累积）、大流归因、flowlet 乱序代价、CRC 换种子无效性。

## 目录

```
netsim/
  topology.py   folded-Clos 构造、最短路 ECMP 下一跳
  hashing.py    crc16/crc32/md5/xor × 字段 × 种子 × mod/mask
  traffic.py    五元组流量生成（三种画像，lognormal/重尾流大小）
  sim.py        逐跳转发、大流调度、flowlet、乱序统计
  analysis.py   负载统计、极化相关性(Cramér's V)、拓扑对称性(Brandes)、大流归因、综合诊断
  mitigate.py   改法场景定义
  recommend.py  配置搜索与推荐
  report.py     自包含 HTML 报告
  cli.py        命令行入口
tests/test_netsim.py
```

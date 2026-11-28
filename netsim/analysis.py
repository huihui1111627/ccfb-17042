"""负载统计、极化归因分析、诊断结论。

诊断三类原因：
  A. 拓扑本身不对称  —— 静态枚举最短路，比较各链路被路径覆盖的期望份额
  B. 哈希逐级相关（极化）—— 在每台交换机上，统计“来自上游出口 p 的流量
     在本机各出口的分布”，用 Cramér's V 量化两级端口选择的相关性
  C. 少数大流       —— 最热链路上大流（>=1MB）的字节占比
"""
from __future__ import annotations

from collections import defaultdict, deque


# ---------- 基础统计 ----------
def gini(xs):
    xs = sorted(xs)
    n = len(xs)
    if n == 0 or sum(xs) == 0:
        return 0.0
    cum = 0.0
    for i, x in enumerate(xs, 1):
        cum += i * x
    return (2 * cum) / (n * sum(xs)) - (n + 1) / n


def _stats(vals):
    n = len(vals)
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / n
    mx = max(vals)
    return {"mean": mean, "max": mx, "min": min(vals),
            "ratio": mx / mean if mean else 0.0,
            "cv": (var ** 0.5) / mean if mean else 0.0,
            "gini": gini(vals)}


def boundary_stats(topo, res):
    """按边界（edge->agg / agg->core / core->agg / agg->edge）统计利用率。

    注意必须遍历拓扑里的全部有向链路：没走到流量的链路利用率是 0，
    漏掉它们会把极化（大量链路空闲）的严重程度算没。"""
    util = res.utilization()
    groups = defaultdict(list)
    for (u, v) in topo.links:
        for a, b in ((u, v), (v, u)):
            groups[topo.boundary_of(a, b)].append(util.get((a, b), 0.0))
    out = {}
    for name, vals in sorted(groups.items()):
        s = _stats(vals)
        s["n_links"] = len(vals)
        s["n_idle"] = sum(1 for v in vals if v < 1e-9)
        # agg->edge 是唯一下一跳（确定性），哈希配置影响不到它
        s["ecmp"] = name != "agg->edge"
        s["hot_links"] = sorted(
            [{"link": "%s>%s" % l, "util": round(util[l], 4)}
             for l in [k for k in util if topo.boundary_of(*k) == name]],
            key=lambda d: -d["util"])[:8]
        out[name] = {k: (round(v, 4) if isinstance(v, float) else v)
                     for k, v in s.items()}
    return out


def worst_ratio(bstats, ecmp_only=True):
    """最差边界的 max/mean；ecmp_only=True 时只看哈希配置能影响的边界。"""
    vals = [s["ratio"] for s in bstats.values()
            if not ecmp_only or s.get("ecmp", True)]
    return max(vals) if vals else 1.0


# ---------- 极化分析 ----------
def cramers_v(table):
    """table: {row: {col: weight}}，按字节加权。"""
    rows = {r: sum(c.values()) for r, c in table.items()}
    cols = defaultdict(float)
    n = 0.0
    for r, c in table.items():
        for k, v in c.items():
            cols[k] += v
            n += v
    if n == 0 or len(rows) < 2 or len(cols) < 2:
        return 0.0
    chi2 = 0.0
    for r, c in table.items():
        for k in cols:
            e = rows[r] * cols[k] / n
            o = c.get(k, 0.0)
            if e > 0:
                chi2 += (o - e) ** 2 / e
    df = min(len(rows), len(cols)) - 1
    return (chi2 / (n * df)) ** 0.5 if df else 0.0


def polarization(topo, res):
    """在每台做 ECMP 决策的交换机上，看上游出口号与本机出口号的相关性。

    返回两个边界：
      edge->agg：在 agg 上统计（入：edge 的出口号；出：agg 的上行口）
      agg->core：在 core 上统计（入：agg 的出口号；出：core 的下行口）
    """
    bounds = {"edge->agg": defaultdict(lambda: defaultdict(float)),
              "agg->core": defaultdict(lambda: defaultdict(float))}
    detail = {"edge->agg": [], "agg->core": []}
    layer_pair = {"agg": "edge->agg", "core": "agg->core"}
    expect_up = {"agg": "edge", "core": "agg"}   # 该层的流量来自哪一层

    for sw in topo.switches:
        layer = topo.layer_of[sw]
        if layer not in layer_pair:
            continue
        bname = layer_pair[layer]
        up_layer = expect_up[layer]
        # 本机 ECMP 出口集合：agg 取上行口；core 取全部口
        if layer == "agg":
            out_ports = {p for p, _ in topo.uplink_ports(sw)}
        else:
            out_ports = set(range(topo.n_ports(sw)))
        per_up = defaultdict(lambda: defaultdict(float))
        for port, ups in res.provenance[sw].items():
            if port not in out_ports:
                continue
            for prev, b in ups.items():
                if prev is None:
                    continue
                up_sw, up_port = prev
                if topo.layer_of[up_sw] != up_layer:
                    continue
                per_up[up_port][port] += b
                bounds[bname][up_port][port] += b
        for up_port, dist in per_up.items():
            total = sum(dist.values())
            if total <= 0:
                continue
            top_port, top_bytes = max(dist.items(), key=lambda kv: kv[1])
            detail[bname].append({
                "switch": sw, "up_port": up_port,
                "n_out_used": len(dist), "n_out_total": len(out_ports),
                "top_out_port": top_port,
                "top_share": round(top_bytes / total, 4),
                "bytes": total})
    out = {}
    for bname, table in bounds.items():
        v = cramers_v(table)
        det = sorted(detail[bname], key=lambda d: -d["top_share"] * d["bytes"])
        out[bname] = {"cramers_v": round(v, 4), "worst": det[:10]}
    return out


# ---------- 拓扑对称性 ----------
def asymmetry(topo):
    """每条 fabric 链路被 edge 间最短路覆盖的期望份额（ECMP 加权）。

    用 Brandes 风格的依赖累积精确计算（只统计 edge 之间的流量），
    O(E_edge * (V+E))，大拓扑也不用采样、没有采样噪声。

    不同边界（edge<->agg 与 agg<->core）承载的跳数份额天然不同
    （pod 内流量只走 2 跳），所以对称性按边界内部比较：
    返回各边界内 max/min 的最大值，接近 1 说明拓扑本身对称。"""
    adj = topo.neighbors
    edges = set(topo.edges)
    linkset = set(topo.links)
    share = defaultdict(float)
    for src in topo.edges:
        dist = {src: 0}
        sigma = {src: 1.0}
        pred = defaultdict(list)
        order = []
        q = deque([src])
        while q:
            u = q.popleft()
            order.append(u)
            for v in adj[u]:
                if v not in dist:
                    dist[v] = dist[u] + 1
                    sigma[v] = sigma[u]
                    pred[v].append(u)
                    q.append(v)
                elif dist[v] == dist[u] + 1:
                    sigma[v] += sigma[u]
                    pred[v].append(u)
        delta = defaultdict(float)
        for w in reversed(order):
            coeff = (1.0 if (w in edges and w != src) else 0.0) + delta[w]
            if coeff == 0.0:
                continue
            sw = sigma[w]
            for v in pred[w]:
                c = sigma[v] / sw * coeff
                share[(v, w) if (v, w) in linkset else (w, v)] += c
                delta[v] += c
    by_boundary = defaultdict(list)
    for link in topo.links:
        layers = {topo.layer_of[link[0]], topo.layer_of[link[1]]}
        bname = "edge<->agg" if "edge" in layers else "agg<->core"
        by_boundary[bname].append(share.get(link, 0.0))
    per_boundary = {}
    worst = 1.0
    for b, vals in sorted(by_boundary.items()):
        r = max(vals) / min(vals) if vals and min(vals) > 0 else 1.0
        per_boundary[b] = round(r, 4)
        worst = max(worst, r)
    return {"ratio": round(worst, 4), "per_boundary": per_boundary,
            "n_pairs": len(edges) * (len(edges) - 1)}


# ---------- 大流归因 ----------
def elephant_attribution(topo, res, hot_frac=0.05):
    util = res.utilization()
    if not util:
        return {"hot_link_big_share": 0.0, "hot_links": []}
    hot = sorted(util, key=util.get, reverse=True)
    n_hot = max(1, int(len(hot) * hot_frac))
    hot = hot[:n_hot]
    tb = sum(res.link_bytes[l] for l in hot)
    bb = sum(res.link_big_bytes[l] for l in hot)
    return {"hot_link_big_share": round(bb / tb, 4) if tb else 0.0,
            "hot_links": [{"link": "%s>%s" % l,
                           "util": round(util[l], 4),
                           "big_share": round(
                               res.link_big_bytes[l] / res.link_bytes[l], 4)}
                          for l in hot[:10]]}


# ---------- 综合诊断 ----------
def diagnose(topo, res, bstats, polar, asym, elephant, experiments=None):
    """experiments: {场景名: 最差边界 max/mean}，用改法的实测效果做归因证据。"""
    exp = experiments or {}
    base_worst = exp.get("baseline") or \
        max((s["ratio"] for s in bstats.values()), default=1.0)
    hash_fix = min([w for n, w in exp.items()
                    if n in ("level-seed", "switch-seed", "varied-fields",
                             "crc32-level-seed")] or [base_worst])
    eleph_fix = exp.get("elephant", base_worst)
    imp_hash = base_worst / hash_fix if hash_fix else 1.0
    imp_eleph = base_worst / eleph_fix if eleph_fix else 1.0

    findings = []
    # A 拓扑（按边界内部比较）
    topo_bad = asym["ratio"] > 1.3
    findings.append({
        "cause": "拓扑不对称",
        "evidence": "各边界内链路最短路覆盖份额 max/min = %s（>1.3 判为不对称，%d 对精确计算）"
                    % (asym["per_boundary"], asym["n_pairs"]),
        "is_primary": topo_bad})
    # B 极化：静态相关性 + 换哈希配置的实测改善
    worst_b, worst_v = None, 0.0
    for bname, p in polar.items():
        if p["cramers_v"] > worst_v:
            worst_b, worst_v = bname, p["cramers_v"]
    polar_bad = worst_v > 0.3 and imp_hash >= 1.25
    findings.append({
        "cause": "哈希逐级相关（极化）",
        "evidence": "边界 %s 上 Cramér's V = %.3f（>0.3 为强相关）；"
                    "换哈希配置后最差 max/mean 从 %.2f 降到 %.2f（改善 %.1f 倍）"
                    % (worst_b, worst_v, base_worst, hash_fix, imp_hash),
        "boundary": worst_b,
        "is_primary": polar_bad and not topo_bad and imp_hash >= imp_eleph})
    # C 大流：静态占比 + 大流调度的实测改善
    big_bad = elephant["hot_link_big_share"] > 0.5 and imp_eleph >= 1.25
    findings.append({
        "cause": "少数大流",
        "evidence": "最热 5%% 链路上 >=1MB 大流字节占比 = %.1f%%；"
                    "大流单独调度后最差 max/mean 从 %.2f 降到 %.2f（改善 %.1f 倍）"
                    % (elephant["hot_link_big_share"] * 100,
                       base_worst, eleph_fix, imp_eleph),
        "is_primary": big_bad and not topo_bad and imp_eleph > imp_hash})
    primary = next((f["cause"] for f in findings if f["is_primary"]), None)
    if primary is None:
        if worst_v > 0.3:
            primary = "哈希逐级相关（极化）"
        elif elephant["hot_link_big_share"] > 0.5:
            primary = "少数大流"
        else:
            primary = "无明显单一原因（接近随机不均匀，或多种因素叠加）"
    return {"primary": primary, "findings": findings}

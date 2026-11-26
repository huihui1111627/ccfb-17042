/* FabricSim frontend: vanilla JS + SVG, no external dependencies. */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const state = {
    payload: null,
    report: null,
    evaluation: null,
    recommendation: null,
    selectedNode: null,
    selectedPair: null,
    selectedVariant: null,
    switchOverrides: {},
    relativeColor: false,
  };

  const SCENARIOS = {
    polarization: {
      note: "相同 CRC32、字段和种子，所有交换机 ECMP=4；这是逐级哈希对齐的高风险配置。",
      topology: { preset: "small", seed: 42, asymmetry: 0 },
      traffic: { profile: "elephant_mice", flow_count: 3000, seed: 7 },
      window_ms: 34,
      hash: { algorithm: "crc32", seed_mode: "same", seed: 9, ecmp_paths: 4 },
      strategy: { mode: "flow_hash", elephant_threshold_bytes: 5_000_000, chunk_bytes: 16384 },
    },
    elephants: {
      note: "每台交换机独立种子、使用全部 ECMP 路径，排除极化；保留少数超大流以观察流尺寸效应。",
      topology: { preset: "small", seed: 42, asymmetry: 0 },
      traffic: { profile: "elephant_mice", flow_count: 4000, seed: 11 },
      window_ms: 45,
      hash: { algorithm: "sha256_64", seed_mode: "node", seed: 21, ecmp_paths: 0 },
      strategy: { mode: "flow_hash", elephant_threshold_bytes: 5_000_000, chunk_bytes: 16384 },
    },
    asymmetry: {
      note: "构造缺链和容量偏差；即使理想 ECMP 预测也会不均，独立哈希不能消除。",
      topology: { preset: "small", seed: 5, asymmetry: 0.35 },
      traffic: { profile: "many_small", flow_count: 6000, seed: 8 },
      window_ms: 12,
      hash: { algorithm: "sha256_64", seed_mode: "node", seed: 3, ecmp_paths: 0 },
      strategy: { mode: "flow_hash", elephant_threshold_bytes: 5_000_000, chunk_bytes: 16384 },
    },
    concentrated: {
      note: "80% 流量打向 4 个热门目的 IP；对称拓扑也会在目的 ToR/AGG 侧形成热点。",
      topology: { preset: "small", seed: 42, asymmetry: 0 },
      traffic: { profile: "concentrated_dests", flow_count: 5000, seed: 13 },
      window_ms: 45,
      hash: { algorithm: "sha256_64", seed_mode: "node", seed: 17, ecmp_paths: 0 },
      strategy: { mode: "flow_hash", elephant_threshold_bytes: 5_000_000, chunk_bytes: 16384 },
    },
    balanced: {
      note: "小规模、大量随机小流、独立种子和全部 ECMP 路径，作为均衡对照。",
      topology: { preset: "demo", seed: 42, asymmetry: 0 },
      traffic: { profile: "many_small", flow_count: 2000, seed: 21 },
      window_ms: 100,
      hash: { algorithm: "sha256_64", seed_mode: "node", seed: 99, ecmp_paths: 0 },
      strategy: { mode: "flow_hash", elephant_threshold_bytes: 5_000_000, chunk_bytes: 16384 },
    },
  };

  function fmtPct(x, digits = 1) {
    if (!Number.isFinite(x)) return "—";
    return `${(x * 100).toFixed(digits)}%`;
  }
  function fmtNum(x) {
    if (!Number.isFinite(x)) return "—";
    return Math.round(x).toLocaleString("zh-CN");
  }
  function fmtBytes(x) {
    x = Number(x || 0);
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (x >= 1024 && i < units.length - 1) { x /= 1024; i++; }
    return `${x.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
  }
  function clamp(x, lo, hi) { return Math.max(lo, Math.min(hi, x)); }

  function utilizationClass(u) {
    if (u >= 0.8) return 4;
    if (u >= 0.6) return 3;
    if (u >= 0.4) return 2;
    if (u >= 0.2) return 1;
    return 0;
  }
  function utilizationColor(u, maxUtil = 1) {
    if (state.relativeColor && maxUtil > 0) {
      const q = clamp(u / maxUtil, 0, 1);
      // blue -> green -> yellow -> orange -> red
      if (q < 0.25) return `hsl(215 85% ${72 - q * 20}%)`;
      if (q < 0.5) return `hsl(145 65% 45%)`;
      if (q < 0.75) return `hsl(45 95% 52%)`;
      return `hsl(${Math.round(40 - 40 * (q - 0.75) * 4)} 85% 50%)`;
    }
    const palette = ["#60a5fa", "#4ade80", "#facc15", "#fb923c", "#dc2626"];
    return palette[utilizationClass(u)];
  }

  function setStatus(message, isError = false) {
    const el = $("#status");
    if (!message) { el.classList.add("hidden"); el.textContent = ""; return; }
    el.textContent = message;
    el.classList.remove("hidden", "error");
    if (isError) el.classList.add("error");
  }

  async function postJSON(url, payload, busyText) {
    setStatus(busyText);
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        throw new Error(data.error || `HTTP ${resp.status}`);
      }
      setStatus("");
      return data;
    } catch (err) {
      setStatus(`请求失败：${err.message}`, true);
      throw err;
    }
  }

  function readPayload() {
    const fields = $$(".fields-box input:checked").map((x) => x.value);
    const chunkKiB = Number($("#chunk-kib").value || 16);
    const thresholdMB = Number($("#elephant-threshold").value || 5);
    return {
      topology: {
        preset: $("#topo-preset").value,
        seed: Number($("#topo-seed").value || 1),
        asymmetry: Number($("#topo-asymmetry").value || 0),
      },
      traffic: {
        profile: $("#traffic-profile").value,
        flow_count: Number($("#flow-count").value || 3000),
        seed: Number($("#traffic-seed").value || 1),
      },
      hash: {
        algorithm: $("#hash-algorithm").value,
        fields,
        seed_mode: $("#seed-mode").value,
        seed: Number($("#hash-seed").value || 1),
        ecmp_paths: Number($("#ecmp-paths").value || 0),
      },
      strategy: {
        mode: $("#strategy-mode").value,
        elephant_threshold_bytes: Math.round(thresholdMB * 1_000_000),
        chunk_bytes: Math.round(chunkKiB * 1024),
      },
      simulation: { window_ms: Number($("#window-ms").value || 100) },
      switch_configs: state.switchOverrides,
      options: { collect_flow_links: true },
    };
  }

  function applyFormFromPayload(p) {
    if (p.topology) {
      $("#topo-preset").value = p.topology.preset || "medium";
      $("#topo-seed").value = p.topology.seed ?? 42;
      $("#topo-asymmetry").value = String(p.topology.asymmetry ?? 0);
    }
    if (p.traffic) {
      $("#traffic-profile").value = p.traffic.profile || "elephant_mice";
      if (p.traffic.flow_count) $("#flow-count").value = p.traffic.flow_count;
      if (p.traffic.seed != null) $("#traffic-seed").value = p.traffic.seed;
    }
    if (p.simulation?.window_ms != null) $("#window-ms").value = p.simulation.window_ms;
    if (p.hash) {
      if (p.hash.algorithm) $("#hash-algorithm").value = p.hash.algorithm;
      if (p.hash.seed_mode) $("#seed-mode").value = p.hash.seed_mode;
      if (p.hash.seed != null) $("#hash-seed").value = p.hash.seed;
      if (p.hash.ecmp_paths != null) $("#ecmp-paths").value = p.hash.ecmp_paths;
      if (Array.isArray(p.hash.fields)) {
        $$(".fields-box input").forEach((cb) => { cb.checked = p.hash.fields.includes(cb.value); });
      }
    }
    if (p.strategy) {
      if (p.strategy.mode) $("#strategy-mode").value = p.strategy.mode;
      if (p.strategy.elephant_threshold_bytes) {
        $("#elephant-threshold").value = p.strategy.elephant_threshold_bytes / 1_000_000;
      }
      if (p.strategy.chunk_bytes) $("#chunk-kib").value = p.strategy.chunk_bytes / 1024;
    }
  }

  function applyScenario(name) {
    const s = SCENARIOS[name];
    if (!s) return;
    state.switchOverrides = {};
    state.selectedNode = null;
    applyFormFromPayload(s);
    $("#scenario-note").textContent = s.note;
    $$("[data-scenario]").forEach((b) => b.classList.toggle("active", b.dataset.scenario === name));
    updateOverrideCount();
  }

  function updateOverrideCount() {
    const n = Object.keys(state.switchOverrides).length;
    $("#override-count").textContent = n ? `当前有 ${n} 台交换机的逐机配置覆盖。` : "";
    $("#btn-clear-overrides").disabled = n === 0;
  }

  async function runSimulation() {
    state.payload = readPayload();
    state.report = await postJSON("/api/simulate", state.payload, "正在逐跳转发并诊断…");
    state.selectedPair = null;
    renderAll();
  }

  function renderAll() {
    if (!state.report) return;
    renderBanner();
    renderKPIs();
    renderTopology();
    renderNodeDetail(state.selectedNode);
    renderLinks();
    renderPolarization();
  }

  function renderBanner() {
    const d = state.report.diagnosis;
    const el = $("#diagnosis-banner");
    if (!d) { el.classList.add("hidden"); return; }
    el.className = `banner primary-${d.primary_cause}`;
    el.innerHTML = `
      <h2>${escapeHtml(d.headline)}</h2>
      <div class="hint">主要判定：<b>${causeName(d.primary_cause)}</b>；CV=${d.balance.cv.toFixed(3)}，Gini=${d.balance.gini.toFixed(3)}，最大利用率=${fmtPct(d.balance.max)}</div>
      <div class="cause-list">
        ${d.ranked_causes.map((c) => `
          <span class="cause-pill">${causeName(c.cause)} · ${(c.score * 100).toFixed(0)}
            ${c.detected ? '<span class="tag bad">命中</span>' : ""}
          </span>`).join("")}
      </div>`;
  }

  function causeName(k) {
    return {
      hash_polarization: "哈希逐级极化",
      elephant_flows: "少数大流",
      topology_asymmetry: "拓扑不对称",
      destination_concentration: "目的地址集中",
      balanced: "基本均衡",
    }[k] || k;
  }

  function renderKPIs() {
    const r = state.report;
    const d = r.diagnosis;
    const ro = r.reorder || {};
    const items = [
      ["交换机", fmtNum(r.summary.switch_count), `${fmtNum(r.summary.link_count)} 条fabric链路`],
      ["流 / 转发记录", fmtNum(r.summary.flow_count), fmtNum(r.summary.forwarding_records)],
      ["负载 CV", d.balance.cv.toFixed(3), "越低越均衡"],
      ["P95 / 最大利用率", `${fmtPct(d.balance.p95, 0)} / ${fmtPct(d.balance.max, 0)}`, `≥80% 物理链路 ${d.links.hot_threshold_0_8_count} 条`],
      ["极化最强分", d.polarization.score.toFixed(2), `${d.polarization.polarized_pair_count} 个强相关交换机对`],
      ["乱序报文", fmtNum(ro.out_of_order_packets || 0), ro.enabled ? fmtPct(ro.out_of_order_packet_rate || 0, 3) : "当前模式不统计"],
    ];
    $("#kpi-row").innerHTML = items.map(([label, value, sub]) => `
      <div class="kpi"><div class="label">${label}</div><div class="value">${value}</div><div class="sub">${escapeHtml(sub)}</div></div>
    `).join("");
  }

  function nodeMap() {
    return Object.fromEntries(state.report.topology.nodes.map((n) => [n.id, n]));
  }
  function nodeName(id) {
    if (id == null) return "—";
    const n = nodeMap()[Number(id)];
    return n ? n.name : String(id);
  }
  function linkMap() {
    return Object.fromEntries(state.report.link_loads.map((l) => [l.link_id, l]));
  }
  function dirByKey() {
    const m = {};
    state.report.link_loads.forEach((l) => { m[l.ab.dkey] = l.ab; m[l.ba.dkey] = l.ba; });
    return m;
  }
  function egressLabel(key) {
    if (!key) return "—";
    if (key.startsWith("host:")) return key.replace("host:", "主机 ");
    const [lid, route] = key.split(":");
    const [from, to] = (route || ">").split(">").map(Number);
    return `${lid} · ${nodeName(from)} → ${nodeName(to)}`;
  }

  function renderTopology() {
    const r = state.report;
    const nodes = r.topology.nodes;
    const map = nodeMap();
    const maxUtil = Math.max(0.001, ...r.link_loads.map((l) => l.utilization));
    const width = 1280, height = 650;
    const accessCount = nodes.filter((n) => n.tier === 0).length;
    const rectW = accessCount > 100 ? 8 : accessCount > 48 ? 12 : accessCount > 24 ? 18 : 42;
    const rectH = accessCount > 100 ? 12 : 18;
    const showLabels = accessCount <= 36;
    const selected = state.selectedNode;
    const connectedNodes = new Set();
    const connectedLinks = new Set();
    if (selected != null) {
      connectedNodes.add(selected);
      r.link_loads.forEach((l) => {
        if (l.a === selected || l.b === selected) {
          connectedLinks.add(l.link_id);
          connectedNodes.add(l.a); connectedNodes.add(l.b);
        }
      });
    }

    const tierTitles = { 2: "Core", 1: "Aggregation", 0: "Access / ToR" };
    let svg = `<svg id="topology-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="拓扑链路负载图">`;
    [70, 310, 570].forEach((y, i) => {
      const tier = 2 - i;
      svg += `<text class="tier-label" x="18" y="${y - 34}">${tierTitles[tier]}</text>`;
    });

    svg += "<g class='links'>";
    r.link_loads.forEach((l) => {
      const a = map[l.a], b = map[l.b];
      if (!a || !b) return;
      const color = utilizationColor(l.utilization, maxUtil);
      const w = 0.8 + 5.5 * clamp(l.utilization / Math.max(maxUtil, 0.25), 0, 1);
      const dim = selected != null && !connectedLinks.has(l.link_id) ? "dim" : "";
      const hi = selected != null && connectedLinks.has(l.link_id) ? "highlight" : "";
      svg += `<line class="topo-link ${dim} ${hi}" data-link="${l.link_id}" x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="${color}" stroke-width="${w}">
        <title>${l.link_id} ${nodeName(l.a)}→${nodeName(l.b)} 最大方向利用率 ${fmtPct(l.utilization, 2)}，预测 ${fmtPct(l.predicted_utilization, 2)}</title>
      </line>`;
    });
    svg += "</g><g class='nodes'>";
    nodes.forEach((n) => {
      const fill = n.tier === 2 ? "#c7d2fe" : n.tier === 1 ? "#bae6fd" : "#bbf7d0";
      const dim = selected != null && !connectedNodes.has(n.id) ? "dim" : "";
      const sel = selected === n.id ? "selected" : "";
      const label = showLabels ? n.name : (n.tier === 2 || n.tier === 1 ? n.name.replace(/^(AGG|CORE)-0?/, "") : "");
      svg += `<g class="topo-node ${dim} ${sel}" data-node="${n.id}" transform="translate(${n.x - rectW / 2},${n.y - rectH / 2})">
        <rect width="${rectW}" height="${rectH}" fill="${fill}"></rect>
        ${label && rectW >= 18 ? `<text x="${rectW / 2}" y="${rectH / 2 + 3.5}">${escapeHtml(label)}</text>` : ""}
        <title>${n.name} (id=${n.id}, T${n.tier}) 点击查看出口与上游来源</title>
      </g>`;
    });
    svg += "</g></svg>";
    $("#topology-container").innerHTML = svg;
    $$(".topo-node", $("#topology-container")).forEach((g) => {
      g.addEventListener("click", () => {
        state.selectedNode = Number(g.dataset.node);
        renderTopology();
        renderNodeDetail(state.selectedNode);
      });
    });
  }

  function renderNodeDetail(nodeId) {
    const panel = $("#node-detail");
    if (nodeId == null || !state.report) {
      panel.innerHTML = `<h2>交换机详情</h2><p class="empty">点击拓扑中的交换机，查看每个出口的负载及其来自哪个上游出口。</p>`;
      return;
    }
    const nv = state.report.node_views.find((n) => n.node_id === nodeId);
    if (!nv) { panel.innerHTML = "<p class='empty'>未找到节点。</p>"; return; }
    const dirs = dirByKey();
    const cfg = nv.switch_config || {};
    const maxEgressBytes = Math.max(1, ...nv.egresses.map((e) => e.bytes));
    const existing = state.switchOverrides[String(nodeId)] || {};

    panel.innerHTML = `
      <h2>${nv.node_name} <span class="tag">T${nv.tier} · ID ${nv.node_id}</span></h2>
      <div class="kv">
        <dt>哈希函数</dt><dd>${escapeHtml(cfg.algorithm || "—")}</dd>
        <dt>参与字段</dt><dd class="mono wrap">${escapeHtml((cfg.fields || []).join(", "))}</dd>
        <dt>种子 / 模式</dt><dd>${cfg.seed} · ${cfg.seed_mode}</dd>
        <dt>ECMP 数量</dt><dd>${cfg.ecmp_paths || "全部最短路径"}</dd>
      </div>
      <h3>出口 → 上游出口来源</h3>
      ${nv.egresses.length ? nv.egresses.map((e) => renderEgress(e, dirs[e.egress_key], maxEgressBytes)).join("") : "<p class='empty'>该节点没有出口统计。</p>"}
      <div class="node-edit">
        <h3>覆盖这台交换机配置</h3>
        <div class="two-col">
          <label>算法
            <select id="node-alg">
              ${["crc32", "fnv1a32", "fnv1a64", "sha256_64"].map((a) => `<option ${a === (existing.algorithm || cfg.algorithm) ? "selected" : ""}>${a}</option>`).join("")}
            </select>
          </label>
          <label>种子 <input id="node-seed" type="number" value="${existing.seed ?? cfg.seed ?? 1}" /></label>
        </div>
        <label>字段（逗号分隔）<input id="node-fields" value="${escapeHtml((existing.fields || cfg.fields || []).join(","))}" /></label>
        <label>ECMP 路径数（0=全部）<input id="node-ecmp" type="number" min="0" max="32" value="${existing.ecmp_paths ?? cfg.ecmp_paths ?? 0}" /></label>
        <div class="row-actions">
          <button class="primary small" id="btn-save-node">保存并重跑</button>
          <button class="small" id="btn-remove-node">删除覆盖</button>
        </div>
      </div>`;

    $("#btn-save-node").addEventListener("click", async () => {
      const fields = $("#node-fields").value.split(",").map((s) => s.trim()).filter(Boolean);
      state.switchOverrides[String(nodeId)] = {
        algorithm: $("#node-alg").value,
        seed: Number($("#node-seed").value),
        fields,
        ecmp_paths: Number($("#node-ecmp").value || 0),
      };
      updateOverrideCount();
      await runSimulation();
    });
    $("#btn-remove-node").addEventListener("click", async () => {
      delete state.switchOverrides[String(nodeId)];
      updateOverrideCount();
      await runSimulation();
    });
  }

  function renderEgress(e, dirStat, maxBytes) {
    const u = dirStat ? dirStat.utilization : 0;
    const color = utilizationColor(u);
    const width = Math.max(2, (e.bytes / maxBytes) * 100);
    const sources = e.sources || [];
    return `
      <div class="egress-block">
        <div class="egress-head">
          <div class="egress-title">${escapeHtml(egressLabel(e.egress_key))}</div>
          <span class="util-pill" style="background:${color}">${fmtPct(u, 1)}</span>
        </div>
        <div class="bar"><i style="width:${width}%;background:${color}"></i></div>
        <div class="hint">${fmtBytes(e.bytes)} · ${fmtNum(e.packets)} 包 · ${e.flow_count || 0} 流 · 选择方式 ${e.selection_method}${e.group_size > 1 ? ` · 组大小 ${e.group_size} · 索引 ${e.selected_index}` : ""}</div>
        ${sources.slice(0, 12).map((s) => `
          <div class="source-row" title="${escapeHtml(s.upstream_egress)}">
            <div class="name">← ${escapeHtml(egressLabel(s.upstream_egress))}</div>
            <div class="pct">${fmtPct(s.byte_share)}</div>
          </div>
          <div class="bar" style="height:5px"><i style="width:${s.byte_share * 100}%"></i></div>
        `).join("")}
        ${sources.length > 12 ? `<div class="hint">另有 ${sources.length - 12} 个来源…</div>` : ""}
      </div>`;
  }

  function renderHistogram(container, histActual, histPred) {
    const maxCount = Math.max(1, ...histActual.map((h) => h.count), ...(histPred || []).map((h) => h.count));
    container.innerHTML = `
      <div class="legend-two"><span><i class="dot blue"></i>实际链路数</span><span><i class="dot orange"></i>理想 ECMP 预测</span></div>
      ${histActual.map((h, i) => `
        <div class="hist-row">
          <div>${h.label}</div>
          <div class="hist-bars">
            <div class="actual" style="width:${(h.count / maxCount) * 100}%"></div>
            ${histPred ? `<div class="pred" style="width:${(histPred[i].count / maxCount) * 100}%"></div>` : ""}
          </div>
          <div>${h.count}</div>
        </div>`).join("")}`;
  }

  function renderLinks() {
    const r = state.report;
    const actualHist = histogramFromValues(r.link_loads.map((l) => l.utilization));
    const predHist = histogramFromValues(r.link_loads.map((l) => l.predicted_utilization));
    renderHistogram($("#load-histogram"), actualHist, predHist);
    const p = r.prediction;
    $("#prediction-metrics").innerHTML = `物理链路口径：Pearson=${p.physical_pearson_utilization.toFixed(3)}，RMSE=${p.physical_rmse_utilization.toFixed(3)}，MAE=${p.physical_mae_utilization.toFixed(3)}。理想预测 CV=${p.physical_predicted.cv.toFixed(3)}，实际 CV=${p.physical_actual.cv.toFixed(3)}。`;

    const mean = r.diagnosis.links.directed_stats.mean;
    const sd = r.diagnosis.links.directed_stats.stdev || 1;
    $("#hot-links-table tbody").innerHTML = r.diagnosis.links.hottest.slice(0, 20).map((d) => {
      const z = (d.utilization - mean) / sd;
      const tf = d.top_flows?.[0];
      return `<tr>
        <td class="mono">${escapeHtml(egressLabel(d.dkey))}</td>
        <td><span class="tag ${d.utilization >= .8 ? "bad" : d.utilization >= .5 ? "warn" : ""}">${fmtPct(d.utilization, 1)}</span></td>
        <td>${fmtPct(d.predicted_utilization, 1)}</td>
        <td>z=${z.toFixed(2)}</td>
        <td class="wrap">${tf ? `${fmtPct(tf.link_byte_share, 0)} · <span class="mono">${tf.src_ip}:${tf.src_port}→${tf.dst_ip}:${tf.dst_port}</span>` : "—"}</td>
      </tr>`;
    }).join("");
  }

  function histogramFromValues(values) {
    const labels = ["0-10%", "10-20%", "20-30%", "30-40%", "40-50%", "50-60%", "60-70%", "70-80%", "80-90%", "90-100%", ">100%"];
    const counts = new Array(labels.length).fill(0);
    values.forEach((v) => {
      const idx = Math.min(labels.length - 1, Math.floor(clamp(v, 0, 1.099) * 10));
      counts[idx]++;
    });
    return labels.map((label, i) => ({ label, count: counts[i] }));
  }

  function renderPolarization() {
    const pol = state.report.diagnosis.polarization;
    $("#polarization-summary").innerHTML = `
      <div class="card">
        <h2>结论：${pol.detected ? "检测到逐级哈希极化" : "未达到强极化阈值"}（最强分 ${pol.score.toFixed(2)}）</h2>
        <p class="hint">${escapeHtml(pol.explanation)}</p>
        <div class="cause-list">
          ${pol.tier_rollup.map((t) => `<span class="cause-pill">${t.tier_pair}：最高分 ${t.max_score.toFixed(2)}，${t.polarized_pair_count}/${t.pair_count} 对强相关，平均组内有效出口 ${t.weighted_effective_egresses.toFixed(2)}</span>`).join("")}
        </div>
      </div>`;

    const tbody = $("#pair-table tbody");
    tbody.innerHTML = pol.pairs.slice(0, 80).map((p) => `
      <tr class="clickable ${state.selectedPair === p.pair_key ? "selected" : ""}" data-pair="${p.pair_key}">
        <td>${p.upstream_name} → ${p.downstream_name}</td>
        <td>${p.tier_pair}</td>
        <td><span class="score-bar"><i style="width:${p.polarization_score * 100}%"></i></span> ${p.polarization_score.toFixed(2)}</td>
        <td>${p.within_ecmp_group_effective_egresses ? p.within_ecmp_group_effective_egresses.toFixed(2) : "—"}</td>
        <td>${p.weighted_distinct_downstream_egresses.toFixed(1)}</td>
        <td>${fmtPct(p.same_index_rate, 0)}</td>
        <td>${p.same_hash_configuration ? "<span class='tag bad'>相同</span>" : "<span class='tag good'>不同</span>"}</td>
      </tr>`).join("");
    $$("tr[data-pair]", tbody).forEach((tr) => tr.addEventListener("click", () => {
      state.selectedPair = tr.dataset.pair;
      renderPolarization();
      renderPairDetail();
    }));
    renderPairDetail();
  }

  function renderPairDetail() {
    const container = $("#pair-detail");
    const pair = state.report.diagnosis.polarization.pairs.find((p) => p.pair_key === state.selectedPair);
    if (!pair) {
      container.innerHTML = `<p class="empty">点击左侧一行，查看同一上游出口到下一级的出口分布。</p>`;
      return;
    }
    container.innerHTML = `
      <h3>${pair.upstream_name} → ${pair.downstream_name} <span class="tag">${pair.tier_pair}</span></h3>
      <div class="kv">
        <dt>极化分</dt><dd>${pair.polarization_score.toFixed(3)} ${pair.polarized ? "<span class='tag bad'>强相关</span>" : ""}</dd>
        <dt>ECMP 组内集中度</dt><dd>${fmtPct(pair.conditional_top_share)}</dd>
        <dt>组内有效出口数</dt><dd>${pair.within_ecmp_group_effective_egresses?.toFixed(2) || "—"}</dd>
        <dt>跨目的前缀总出口数</dt><dd>${pair.weighted_distinct_downstream_egresses.toFixed(2)}（有效 ${pair.weighted_effective_downstream_egresses.toFixed(2)}）</dd>
        <dt>相同索引率</dt><dd>${fmtPct(pair.same_index_rate)}，随机期望约 ${fmtPct(pair.expected_same_index_rate)}</dd>
      </div>
      ${pair.groups.map((g) => `
        <div class="egress-block">
          <b>上游出口：</b>${escapeHtml(egressLabel(g.upstream_egress))}
          <div class="hint">总流量 ${fmtBytes(g.bytes)}；跨所有目的前缀观察到 ${g.distinct_downstream_egress_count} 个下游出口，有效出口数 ${g.effective_downstream_egress_count}。</div>
          <h3>下游 ECMP 组（按候选出口集合区分）</h3>
          ${g.ecmp_groups.map((eg) => `
            <div class="egress-block">
              <div><b>组大小 ${eg.group_size}</b> · ${fmtBytes(eg.bytes)} · 实际出口 ${eg.distinct_egress_count} · 有效 ${eg.effective_egress_count}</div>
              ${eg.egresses.map((e) => `
                <div class="source-row"><div class="name">${escapeHtml(egressLabel(e.egress_key))}</div><div class="pct">${fmtPct(e.byte_share)}</div></div>
                <div class="bar"><i style="width:${e.byte_share * 100}%"></i></div>
              `).join("")}
            </div>`).join("")}
        </div>`).join("")}`;
  }

  async function runEvaluate() {
    state.payload = readPayload();
    state.evaluationBasePayload = JSON.parse(JSON.stringify(state.payload));
    const result = await postJSON("/api/evaluate", state.payload, "正在真跑 10+ 种改法，片段越细越耗时…");
    state.evaluation = result;
    state.report = result.baseline;
    state.selectedVariant = result.recommended_balance_variant;
    renderAll();
    renderVariants();
    switchTab("evaluation");
  }

  function renderVariants() {
    const ev = state.evaluation;
    if (!ev) return;
    const tbody = $("#variant-table tbody");
    const rows = [variantRow("baseline", "基线（当前配置）", "不应用修改", ev.baseline, null), ...ev.variants.map((v) => variantRow(v.id, v.name, v.description, v, v))];
    tbody.innerHTML = rows.join("");
    $$("tr[data-variant]").forEach((tr) => tr.addEventListener("click", (e) => {
      if (e.target.tagName === "BUTTON") return;
      state.selectedVariant = tr.dataset.variant;
      renderVariants();
      renderVariantDetail();
    }));
    $$("button[data-apply-variant]").forEach((btn) => btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const id = btn.dataset.applyVariant;
      if (id === "baseline") {
        if (state.evaluationBasePayload) {
          applyFormFromPayload(state.evaluationBasePayload);
          state.switchOverrides = state.evaluationBasePayload.switch_configs || {};
        } else {
          state.switchOverrides = {};
        }
      } else {
        const v = ev.variants.find((x) => x.id === id);
        mergeApplyPayload(v.apply_payload);
      }
      updateOverrideCount();
      await runSimulation();
    }));
    renderVariantDetail();
  }

  function variantRow(id, name, desc, compact, variant) {
    const b = compact.diagnosis ? {
      cv: compact.diagnosis.balance.cv,
      gini: compact.diagnosis.balance.gini,
      p95: compact.diagnosis.balance.p95,
      max: compact.diagnosis.balance.max,
    } : compact.balance;
    const pred = compact.prediction;
    const pol = compact.diagnosis ? compact.diagnosis.polarization : compact.polarization;
    const ro = compact.reorder || {};
    return `<tr class="clickable ${state.selectedVariant === id ? "selected" : ""}" data-variant="${id}" title="${escapeHtml(desc || "")}">
      <td class="wrap"><b>${escapeHtml(name)}</b><div class="hint">${escapeHtml(desc || "")}</div></td>
      <td>${b.cv.toFixed(3)}</td>
      <td>${b.gini.toFixed(3)}</td>
      <td>${fmtPct(b.p95, 1)}</td>
      <td>${fmtPct(b.max, 1)}</td>
      <td>${pred.pearson_utilization.toFixed(3)}</td>
      <td>${pol.score.toFixed(2)}</td>
      <td>${fmtNum(ro.out_of_order_packets || 0)}</td>
      <td>${ro.enabled ? fmtPct(ro.out_of_order_packet_rate || 0, 3) : "—"}</td>
      <td><button data-apply-variant="${id}" class="small primary">应用查看</button></td>
    </tr>`;
  }

  function mergeApplyPayload(patch) {
    if (!patch) return;
    if (patch.hash) {
      Object.entries(patch.hash).forEach(([k, v]) => {
        if (k === "fields" && Array.isArray(v)) {
          $$(".fields-box input").forEach((cb) => { cb.checked = v.includes(cb.value); });
        } else {
          const id = ({ algorithm: "#hash-algorithm", seed_mode: "#seed-mode", seed: "#hash-seed", ecmp_paths: "#ecmp-paths" })[k];
          if (id) $(id).value = v;
        }
      });
    }
    if (patch.strategy) {
      Object.entries(patch.strategy).forEach(([k, v]) => {
        if (k === "mode") $("#strategy-mode").value = v;
        if (k === "elephant_threshold_bytes") $("#elephant-threshold").value = v / 1e6;
        if (k === "chunk_bytes") $("#chunk-kib").value = v / 1024;
      });
    }
    if (patch.switch_configs) state.switchOverrides = patch.switch_configs;
  }

  function renderVariantDetail() {
    const ev = state.evaluation;
    if (!ev || !state.selectedVariant) return;
    let data;
    if (state.selectedVariant === "baseline") {
      const b = ev.baseline;
      data = {
        actual_histogram: histogramFromValues(b.link_loads.map((l) => l.utilization)),
        predicted_histogram: histogramFromValues(b.link_loads.map((l) => l.predicted_utilization)),
        reorder: b.reorder,
      };
    } else {
      data = ev.variants.find((v) => v.id === state.selectedVariant);
    }
    if (!data) return;
    renderHistogram($("#variant-histogram"), data.actual_histogram, data.predicted_histogram);
    const ro = data.reorder || {};
    $("#variant-reorder").innerHTML = ro.enabled ? `
      <div class="kv">
        <dt>乱序报文（OFO）</dt><dd><b>${fmtNum(ro.out_of_order_packets)}</b> / ${fmtNum(ro.simulated_packets)}，比例 ${fmtPct(ro.out_of_order_packet_rate, 4)}</dd>
        <dt>被超越的迟到报文</dt><dd>${fmtNum(ro.late_packets)}（${fmtPct(ro.late_packet_rate, 4)}）</dd>
        <dt>受影响流</dt><dd>${fmtNum(ro.out_of_order_flows)}，比例 ${fmtPct(ro.out_of_order_flow_rate, 2)}</dd>
        <dt>片段数</dt><dd>${fmtNum(ro.sprayed_chunks)}</dd>
        <dt>路径时延差</dt><dd>平均 ${ro.mean_path_delay_spread_us?.toFixed(2)} µs，最大 ${ro.max_path_delay_spread_us?.toFixed(2)} µs</dd>
      </div>
      <p>${escapeHtml(ro.metric_definition || "")}</p>
      <p class="hint">模型包含链路传播抖动和按利用率估算的排队时延；片段越小，发送间隔越短，路径时延差越容易导致超越。</p>
    ` : `<p class="empty">该方案保持流顺序转发，不产生片段间路径切换，因此乱序报文数为 0。</p>`;
  }

  async function runRecommend() {
    state.payload = readPayload();
    const rec = await postJSON("/api/recommend", state.payload, "正在实测哈希算法/字段候选并生成逐机种子…");
    state.recommendation = rec;
    renderRecommend();
    switchTab("recommend");
  }

  function renderRecommend() {
    const rec = state.recommendation;
    if (!rec) return;
    const s = rec.selected;
    const exp = rec.expected_compact;
    const base = rec.baseline_compact;
    $("#recommend-summary").innerHTML = `
      <div class="card">
        <h2>推荐：${s.algorithm} + 字段 [${s.fields.join(", ")}] + 每机唯一种子 + 每机最大可用 ECMP 宽度</h2>
        <p class="hint">${escapeHtml(rec.strategy_recommendation.reason)}</p>
        <div class="cause-list">
          <span class="cause-pill">预期 CV：${base.balance.cv.toFixed(3)} → <b>${exp.balance.cv.toFixed(3)}</b></span>
          <span class="cause-pill">最大利用率：${fmtPct(base.balance.max)} → <b>${fmtPct(exp.balance.max)}</b></span>
          <span class="cause-pill">极化分：${base.polarization.score.toFixed(2)} → <b>${exp.polarization.score.toFixed(2)}</b></span>
          <span class="cause-pill">附加策略：${rec.strategy_recommendation.mode}${rec.strategy_recommendation.chunk_bytes ? ` / ${rec.strategy_recommendation.chunk_bytes / 1024}KiB` : ""}</span>
        </div>
      </div>`;
    $("#candidate-table tbody").innerHTML = rec.candidates.map((c) => `
      <tr>
        <td>${c.algorithm}</td><td class="wrap">${c.field_profile_name}<div class="hint mono">${c.fields.join(",")}</div></td>
        <td>${c.score.toFixed(3)}</td><td>${c.cv.toFixed(3)}</td><td>${fmtPct(c.max_utilization, 1)}</td>
        <td>${c.polarization_score.toFixed(2)}</td><td>${c.prediction_pearson.toFixed(3)}</td>
      </tr>`).join("");
    $("#btn-apply-recommend").disabled = false;
    $("#btn-download-recommend").disabled = false;
    renderSwitchConfigTable();
  }

  function renderSwitchConfigTable() {
    const rec = state.recommendation;
    if (!rec) return;
    const q = ($("#switch-filter").value || "").trim().toLowerCase();
    const rows = Object.values(rec.switch_configs).filter((c) => {
      if (!q) return true;
      const node = state.report?.topology.nodes.find((n) => n.id === c.node_id);
      return String(c.node_id).includes(q) || (node?.name || "").toLowerCase().includes(q);
    });
    $("#switch-config-table tbody").innerHTML = rows.slice(0, 400).map((c) => {
      const name = state.report?.topology.nodes.find((n) => n.id === c.node_id)?.name || "";
      return `<tr>
        <td>${c.node_id}</td><td>${name}</td><td>T${c.seed_mode ? "" : ""}${tierForNode(c.node_id)}</td>
        <td>${c.algorithm}</td><td class="wrap mono">${c.fields.join(",")}</td><td>${c.seed}</td><td>${c.ecmp_paths}</td>
      </tr>`;
    }).join("");
  }
  function tierForNode(id) {
    return state.report?.topology.nodes.find((n) => n.id === Number(id))?.tier ?? "?";
  }

  function switchTab(name) {
    $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
  }

  function escapeHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }

  // Event wiring.
  $$(".tab").forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab)));
  $("#btn-run").addEventListener("click", () => runSimulation().catch(() => {}));
  $("#btn-evaluate").addEventListener("click", () => runEvaluate().catch(() => {}));
  $("#btn-recommend").addEventListener("click", () => runRecommend().catch(() => {}));
  $$("[data-scenario]").forEach((b) => b.addEventListener("click", () => applyScenario(b.dataset.scenario)));
  $("#relative-color").addEventListener("change", (e) => { state.relativeColor = e.target.checked; renderTopology(); });
  $("#btn-clear-overrides").addEventListener("click", async () => {
    state.switchOverrides = {};
    updateOverrideCount();
    await runSimulation().catch(() => {});
  });
  $("#switch-filter").addEventListener("input", renderSwitchConfigTable);
  $("#btn-apply-recommend").addEventListener("click", async () => {
    const rec = state.recommendation;
    state.switchOverrides = rec.switch_configs;
    applyFormFromPayload(rec.apply_payload);
    updateOverrideCount();
    await runSimulation().catch(() => {});
    switchTab("topology");
  });
  $("#btn-download-recommend").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(state.recommendation.switch_configs, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = "switch-hash-configs.json"; a.click();
    URL.revokeObjectURL(url);
  });

  // Initial state.
  applyScenario("polarization");
  runSimulation().catch(() => {});
})();

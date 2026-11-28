"""生成自包含 HTML 报告：拓扑图按链路负载着色，点击交换机下钻查看
每个出口分到的流量来自上游哪些出口；场景可切换对比。"""
from __future__ import annotations

import json

_HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<title>netsim 报告 - __TITLE__</title>
<style>
 body{font-family:-apple-system,"PingFang SC",sans-serif;margin:20px;color:#222}
 h1{font-size:20px} h2{font-size:16px;margin-top:28px;border-bottom:1px solid #ddd;padding-bottom:4px}
 table{border-collapse:collapse;font-size:12px;margin:8px 0}
 th,td{border:1px solid #ccc;padding:3px 8px;text-align:right}
 th{background:#f4f4f4} td.l,th.l{text-align:left}
 .btn{padding:4px 12px;margin-right:6px;border:1px solid #888;background:#fff;cursor:pointer;border-radius:4px}
 .btn.on{background:#0366d6;color:#fff;border-color:#0366d6}
 #wrap{display:flex;gap:16px}
 #svgbox{flex:1;overflow:auto;border:1px solid #eee}
 #side{width:380px;font-size:12px;max-height:80vh;overflow:auto}
 .bar{height:8px;background:#0366d6;display:inline-block;vertical-align:middle}
 .tag{display:inline-block;padding:1px 6px;border-radius:3px;font-size:11px;color:#fff}
 .good{background:#2ca02c}.warn{background:#e8a000}.bad{background:#d62728}
 .mono{font-family:Menlo,monospace;font-size:11px}
 #meta{color:#555;font-size:12px}
</style>
</head>
<body>
<h1>多级交换网络转发模拟报告</h1>
<div id="meta"></div>
<h2>1. 场景对比（链路负载均衡度 + 乱序）</h2>
<div id="scenBtns"></div>
<div id="metrics"></div>
<h2>2. 拓扑（链路按负载着色，点击交换机下钻）</h2>
<div id="wrap">
  <div id="svgbox"><svg id="topo"></svg></div>
  <div id="side"><p style="color:#888">点击一台交换机，查看它每个出口分到的流量来自上游哪些出口。</p></div>
</div>
<h2>3. 极化分析（基线场景：两级之间端口选择的相关性）</h2>
<div id="polar"></div>
<h2>4. 诊断结论</h2>
<div id="diag"></div>
<h2>5. 推荐配置</h2>
<div id="rec"></div>
<script>
const DATA = __DATA__;
const $ = id => document.getElementById(id);
let cur = Object.keys(DATA.scenarios)[0];

function fmtB(b){if(b>=1e9)return (b/1e9).toFixed(2)+" GB";if(b>=1e6)return (b/1e6).toFixed(2)+" MB";if(b>=1e3)return (b/1e3).toFixed(1)+" KB";return b+" B"}
function pct(x){return (x*100).toFixed(1)+"%"}
function cls(r){return r<1.3?"good":(r<2?"warn":"bad")}
function utilColor(u){
  u=Math.max(0,Math.min(1,u));
  let r,g;
  if(u<0.5){const t=u/0.5;r=Math.round(44+t*(255-44));g=Math.round(160+t*(215-160));}
  else{const t=(u-0.5)/0.5;r=255;g=Math.round(215*(1-t)+39*t);}
  return "rgb("+r+","+g+",40)";
}

// ---------- 元信息 ----------
(function(){
  const m=DATA.meta;
  $("meta").innerHTML =
    "拓扑 <b>"+m.topo+"</b>（"+m.n_switches+" 台交换机 / "+m.n_links+" 条链路 / "+m.capacity_gbps+"G） · "+
    "流量画像 <b>"+m.profile+"</b> · "+m.n_flows+" 条流 · 总流量 "+fmtB(m.total_bytes)+
    " · 模拟时长 "+(m.duration_s*1000).toFixed(1)+" ms · 随机种子 "+m.seed+
    "<br>流量分布: p50="+fmtB(m.flow_stats.p50)+" p99="+fmtB(m.flow_stats.p99)+
    " max="+fmtB(m.flow_stats.max)+" top1%流字节占比="+pct(m.flow_stats.top1pct_byte_share);
})();

// ---------- 场景按钮 + 指标 ----------
function renderBtns(){
  $("scenBtns").innerHTML = Object.keys(DATA.scenarios).map(n=>
    '<button class="btn'+(n===cur?" on":"")+'" onclick="setScen(\\''+n+'\\')">'+n+'</button>').join("");
}
window.setScen = function(n){cur=n;renderBtns();renderMetrics();colorLinks();};

function renderMetrics(){
  const s=DATA.scenarios[cur];
  let h="<p style='font-size:12px;color:#555'>"+s.desc+"</p><table><tr><th class='l'>边界</th>"+
        "<th>链路数</th><th>平均利用率</th><th>最大利用率</th><th>max/mean</th><th>变异系数</th><th>基尼系数</th></tr>";
  for(const b in s.boundary){
    const st=s.boundary[b];
    h+="<tr><td class='l'>"+b+(st.ecmp?"":" <span style='color:#999'>(无ECMP)</span>")+"</td><td>"+st.n_links+"</td><td>"+pct(st.mean)+"</td><td>"+pct(st.max)+
       "</td><td><span class='tag "+cls(st.ratio)+"'>"+st.ratio.toFixed(2)+"</span></td><td>"+
       st.cv.toFixed(3)+"</td><td>"+st.gini.toFixed(3)+"</td></tr>";
  }
  h+="</table>";
  if(s.reorder)
    h+="<p>乱序报文：<b>"+Math.round(s.reorder.pkts).toLocaleString()+"</b> / "+
       Math.round(s.reorder.total).toLocaleString()+"（"+pct(s.reorder.ratio)+"）"+
       " —— flowlet/逐包切换类方案才非零</p>";
  else h+="<p>乱序报文：0（流被固定在单一路径）</p>";
  $("metrics").innerHTML=h;
}

// ---------- 拓扑图 ----------
const pos={};
(function layout(){
  const layers={edge:[],agg:[],core:[]};
  DATA.switches.forEach(s=>layers[s.layer].push(s));
  const xs={edge:70,agg:390,core:710};
  let maxN=Math.max(layers.edge.length,layers.agg.length,layers.core.length);
  const H=Math.max(220,maxN*16+40);
  for(const lay in layers){
    const arr=layers[lay],n=arr.length;
    arr.forEach((s,i)=>{pos[s.id]={x:xs[lay],y:n===1?H/2:30+i*(H-60)/(n-1)};});
  }
  const svg=$("topo");
  svg.setAttribute("width",780);svg.setAttribute("height",H);
  let h="";
  DATA.links.forEach(l=>{
    const a=pos[l.a],b=pos[l.b];
    h+='<line id="lk_'+l.id+'" x1="'+a.x+'" y1="'+a.y+'" x2="'+b.x+'" y2="'+b.y+
       '" stroke="#ccc" stroke-width="1.5"><title></title></line>';
  });
  DATA.switches.forEach(s=>{
    const p=pos[s.id],r=DATA.switches.length>120?4:8;
    h+='<circle cx="'+p.x+'" cy="'+p.y+'" r="'+r+'" fill="#fff" stroke="#0366d6" stroke-width="2" '+
       'style="cursor:pointer" onclick="showSw(\\''+s.id+'\\')"><title>'+s.id+'</title></circle>';
    if(DATA.switches.length<=60)
      h+='<text x="'+(p.x-4)+'" y="'+(p.y-10)+'" font-size="9" text-anchor="middle" fill="#555">'+s.id+'</text>';
  });
  h+='<text x="70" y="14" font-size="11" text-anchor="middle">edge</text>'+
     '<text x="390" y="14" font-size="11" text-anchor="middle">agg</text>'+
     '<text x="710" y="14" font-size="11" text-anchor="middle">core</text>';
  svg.innerHTML=h;
})();

function colorLinks(){
  const s=DATA.scenarios[cur];
  DATA.links.forEach(l=>{
    const u=s.util[l.id]||0;
    const el=document.getElementById("lk_"+l.id);
    el.setAttribute("stroke",utilColor(u));
    el.setAttribute("stroke-width",u>0.8?3:(u>0.5?2:1.2));
    el.firstChild.textContent=l.a+" ↔ "+l.b+"  利用率(双向取大): "+pct(u);
  });
}

// ---------- 交换机下钻 ----------
window.showSw = function(id){
  const s=DATA.scenarios[cur];
  const pb=s.port_bytes[id]||[];
  const prov=s.prov[id]||{};
  const total=pb.reduce((a,b)=>a+b,0);
  let h="<h3 style='margin:4px 0'>"+id+"（"+cur+"）</h3>";
  h+="<table><tr><th>出口</th><th class='l'>邻居</th><th>字节</th><th>占比</th><th class='l'>上游来源（交换机:出口 → 占比）</th></tr>";
  pb.forEach((b,p)=>{
    if(!b)return;
    const nbr=(DATA.neighbors[id]||[])[p];
    let ups="";
    if(prov[p]){
      const arr=Object.entries(prov[p]).sort((a,b)=>b[1]-a[1]).slice(0,6);
      ups=arr.map(([k,v])=>{const w=v/b;
        return "<div>"+k+" <span class='bar' style='width:"+Math.round(w*120)+"px'></span> "+pct(w)+"</div>";}).join("");
    }
    h+="<tr><td>"+p+"</td><td class='l'>"+(nbr||"")+"</td><td>"+fmtB(b)+"</td><td>"+pct(b/total)+"</td><td class='l'>"+ups+"</td></tr>";
  });
  h+="</table>";
  $("side").innerHTML=h;
};

// ---------- 极化分析 ----------
(function(){
  const P=DATA.analysis.polar;
  let h="";
  for(const b in P){
    const v=P[b].cramers_v;
    h+="<h3 style='font-size:13px'>边界 "+b+"：Cramér's V = "+v+
       " <span class='tag "+(v>0.3?"bad":"good")+"'>"+(v>0.3?"强相关（极化）":"弱相关")+"</span></h3>";
    h+="<table><tr><th class='l'>交换机</th><th>上游出口</th><th>用到的本机出口</th>"+
       "<th>最集中的出口</th><th>集中度</th><th>字节</th></tr>";
    P[b].worst.forEach(d=>{
      h+="<tr><td class='l'>"+d.switch+"</td><td>"+d.up_port+"</td><td>"+d.n_out_used+" / "+d.n_out_total+
         "</td><td>"+d.top_out_port+"</td><td>"+pct(d.top_share)+"</td><td>"+fmtB(d.bytes)+"</td></tr>";
    });
    h+="</table>";
  }
  $("polar").innerHTML=h;
})();

// ---------- 诊断 ----------
(function(){
  const d=DATA.analysis.diag;
  let h="<p>主要原因判定：<b>"+d.primary+"</b></p><table><tr><th class='l'>候选原因</th><th class='l'>证据</th><th>判定</th></tr>";
  d.findings.forEach(f=>{
    h+="<tr><td class='l'>"+f.cause+"</td><td class='l'>"+f.evidence+"</td><td>"+(f.is_primary?"✅":"—")+"</td></tr>";
  });
  h+="</table>";
  const e=DATA.analysis.elephant;
  h+="<p class='mono'>最热链路明细（大流占比）："+e.hot_links.map(x=>x.link+" u="+pct(x.util)+" 大流"+pct(x.big_share)).join("；")+"</p>";
  $("diag").innerHTML=h;
})();

// ---------- 推荐 ----------
(function(){
  const r=DATA.recommendation;
  if(!r){$("rec").innerHTML="<p>未运行（--no-recommend）</p>";return;}
  let h="<p>推荐方案：<b>"+r.best_name+"</b>（最差边界 max/mean = "+r.worst_ratio+
        "，乱序占比 "+pct(r.reorder_ratio)+"）</p>";
  h+="<table><tr><th class='l'>层</th><th class='l'>哈希函数</th><th class='l'>参与字段</th><th>种子</th><th class='l'>选口</th></tr>";
  for(const lay in r.per_level_config){
    const c=r.per_level_config[lay];
    h+="<tr><td class='l'>"+lay+"</td><td class='l'>"+c.func+"</td><td class='l'>"+c.fields.join("+")+
       "</td><td>"+c.seed+"</td><td class='l'>"+c.method+"</td></tr>";
  }
  h+="</table>";
  if(r.elephant_threshold)h+="<p>大流单独调度阈值："+fmtB(r.elephant_threshold)+"</p>";
  if(r.flowlet_size)h+="<p>flowlet 平均大小："+fmtB(r.flowlet_size)+"</p>";
  h+="<h3 style='font-size:13px'>候选方案实测对比</h3><table><tr><th class='l'>方案</th><th>最差max/mean</th><th>乱序占比</th><th>综合分</th></tr>";
  r.candidates.forEach(c=>{
    h+="<tr><td class='l'>"+c.name+"</td><td>"+c.worst_ratio+"</td><td>"+pct(c.reorder_ratio)+"</td><td>"+c.score+"</td></tr>";
  });
  h+="</table>";
  $("rec").innerHTML=h;
})();

renderBtns();renderMetrics();colorLinks();
</script>
</body>
</html>
"""


def render_html(report_data, title):
    payload = json.dumps(report_data, ensure_ascii=False).replace("</", "<\\/")
    return _HTML.replace("__DATA__", payload).replace("__TITLE__", title)

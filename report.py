"""Builds results/report.html: a self-contained page (no internet needed)
with charts of read() vs mmap(). Called by bench.py, or on its own:

    python3 report.py            # rebuild from results/results.json
"""
import json
import os

from common import RESULTS_DIR

TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>mmap vs read()</title>
<style>
:root{--bg:#f7f7f5;--card:#fff;--fg:#1d1d1f;--muted:#6b6b70;--line:#e3e3e0;
 --read:#d9822b;--mmap:#2b6fd9;--good:#1f8a4c;--bad:#c0392b}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--card:#1e1e21;--fg:#ececef;
 --muted:#9a9aa2;--line:#33333a;--read:#f0a15a;--mmap:#6aa1ff;--good:#4cc27e;--bad:#ff6b5e}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:28px 16px 60px}
h1{margin:0 0 4px;font-size:28px} h2{font-size:18px;margin:0 0 4px}
.sub{color:var(--muted);margin:0 0 22px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-bottom:22px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.big{font-size:30px;font-weight:700} .muted{color:var(--muted);font-size:13px}
.tabs{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 14px}
.tabs button{border:1px solid var(--line);background:var(--card);color:var(--fg);
 padding:6px 12px;border-radius:999px;cursor:pointer;font:inherit;font-size:13px}
.tabs button.on{background:var(--fg);color:var(--bg);border-color:var(--fg)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px;margin-bottom:22px}
.legend{display:flex;gap:14px;font-size:13px;color:var(--muted);margin-bottom:10px}
.dot{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:5px;vertical-align:-1px}
svg{width:100%;height:auto;display:block} svg text{fill:var(--muted);font-size:11px}
.wrap{overflow-x:auto} table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:right;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
th:nth-child(-n+3),td:nth-child(-n+3){text-align:left}
th{color:var(--muted);font-weight:600}
</style></head><body><main>
<h1>Memory-mapped files vs read()</h1>
<p class="sub" id="sub"></p>
<div class="cards" id="cards"></div>
<div class="legend"><span><i class="dot" style="background:var(--read)"></i>read() + buffer copy</span>
<span><i class="dot" style="background:var(--mmap)"></i>mmap() zero-copy</span></div>
<div class="tabs" id="tabs"></div>
<div class="grid" id="charts"></div>
<div class="card" id="hotcard" style="margin-bottom:22px"><h2>Test 2: time per pass over the hot region</h2>
<p class="muted">Pass 1 is the cold pass (page faults); later passes are served from RAM.</p>
<div id="hot"></div></div>
<div class="card"><h2>All measurements</h2><div class="wrap"><table id="tbl"></table></div></div>
</main><script>
const R = __DATA__;
const TESTS = {sequential:"Test 1: sequential scan", hot:"Test 2: repeated hot region", sparse:"Test 3: sparse random lookups"};
const METRICS = {
  wall_s:{label:"Time", fmt:v=>v<1?(v*1000).toFixed(1)+" ms":v.toFixed(2)+" s", better:"lower"},
  throughput:{label:"Throughput", fmt:(v,r)=>fmtN(v)+" "+r.throughput_unit, better:"higher"},
  minor_faults:{label:"Minor page faults", fmt:v=>fmtN(v), better:"lower"},
  major_faults:{label:"Major page faults", fmt:v=>fmtN(v), better:"lower"},
  syscalls:{label:"System calls", fmt:v=>fmtN(v), better:"lower", log:true},
  rss:{label:"Peak RSS (extra)", fmt:v=>fmtB(v), better:"lower"},
  cpu_sys_s:{label:"Kernel CPU time", fmt:v=>(v*1000).toFixed(1)+" ms", better:"lower"},
};
const ORDER = ["small","medium","large"];
function fmtN(v){return v>=1e6?(v/1e6).toFixed(1)+"M":v>=1e4?(v/1e3).toFixed(0)+"k":Math.round(v).toLocaleString()}
function fmtB(v){const u=["B","KiB","MiB","GiB"];let i=0;while(v>=1024&&i<3){v/=1024;i++}return v.toFixed(1)+" "+u[i]}
function val(r,m){return m==="rss"?Math.max(0,r.peak_rss_bytes-r.rss_start_bytes):r[m]}
function get(t,d,m){return R.find(r=>r.test===t&&r.dataset===d&&r.method===m)}
const tests=[...new Set(R.map(r=>r.test))], dsets=ORDER.filter(d=>R.some(r=>r.dataset===d));
const sizeOf=d=>fmtB(R.find(r=>r.dataset===d).file_bytes);

document.getElementById("sub").textContent =
  `${R[0].mode} page cache · datasets: ${dsets.map(d=>d+" ("+sizeOf(d)+")").join(", ")}`;

// summary cards: speedup on the largest dataset of every test
document.getElementById("cards").innerHTML = tests.map(t=>{
  const d=[...dsets].reverse().find(d=>get(t,d,"read")&&get(t,d,"mmap"));
  const s=get(t,d,"read").wall_s/get(t,d,"mmap").wall_s;
  return `<div class="card"><div class="muted">${TESTS[t]} · ${d}</div>
   <div class="big" style="color:var(${s>=1?"--good":"--bad"})">${s.toFixed(2)}×</div>
   <div class="muted">mmap is ${s>=1?"faster":"slower"} than read()</div></div>`}).join("");

let metric="wall_s";
function tabs(){document.getElementById("tabs").innerHTML=Object.entries(METRICS).map(([k,m])=>
  `<button class="${k===metric?"on":""}" onclick="metric='${k}';draw()">${m.label}</button>`).join("")}

function bars(t){
  const M=METRICS[metric], W=360,H=230,pl=10,pb=34,pt=22;
  const rows=dsets.filter(d=>get(t,d,"read"));
  const vals=rows.flatMap(d=>["read","mmap"].map(m=>val(get(t,d,m),metric)));
  const tf=M.log?(v=>Math.log10(1+v)):(v=>v), max=Math.max(...vals.map(tf),1e-12);
  const gw=(W-pl*2)/rows.length, bw=Math.min(46,gw/3);
  let s=`<svg viewBox="0 0 ${W} ${H}"><line x1="${pl}" x2="${W-pl}" y1="${H-pb}" y2="${H-pb}" stroke="var(--line)"/>`;
  rows.forEach((d,i)=>{
    const cx=pl+gw*i+gw/2;
    ["read","mmap"].forEach((m,j)=>{
      const r=get(t,d,m), v=val(r,metric), h=(H-pb-pt)*tf(v)/max, x=cx+(j?2:-bw-2), y=H-pb-h;
      s+=`<rect x="${x}" y="${y}" width="${bw}" height="${Math.max(h,1)}" rx="3" fill="var(--${m})"><title>${m} ${d}: ${M.fmt(v,r)}</title></rect>`;
      s+=`<text x="${x+bw/2}" y="${y-5}" text-anchor="middle">${M.fmt(v,r)}</text>`;
    });
    s+=`<text x="${cx}" y="${H-pb+16}" text-anchor="middle">${d} · ${sizeOf(d)}</text>`;
  });
  return s+"</svg>";
}
function draw(){
  tabs();
  document.getElementById("charts").innerHTML=tests.map(t=>
    `<div class="card"><h2>${TESTS[t]}</h2><p class="muted">${METRICS[metric].label} — ${METRICS[metric].better} is better${METRICS[metric].log?" (log scale)":""}</p>${bars(t)}</div>`).join("");
}
draw();

// hot region pass times
(function(){
  const d=[...dsets].reverse().find(d=>get("hot",d,"read"));
  if(!d){document.getElementById("hotcard").remove();return}
  const a=get("hot",d,"read").pass_times, b=get("hot",d,"mmap").pass_times;
  const W=720,H=220,pl=56,pb=28,pt=12, max=Math.max(...a,...b), n=a.length;
  const X=i=>pl+(W-pl-36)*i/(n-1||1), Y=v=>H-pb-(H-pb-pt)*v/max;
  let s=`<svg viewBox="0 0 ${W} ${H}">`;
  for(let k=0;k<=4;k++){const v=max*k/4;s+=`<line x1="${pl}" x2="${W-36}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)"/><text x="${pl-6}" y="${Y(v)+4}" text-anchor="end">${(v*1000).toFixed(0)} ms</text>`}
  [["read",a],["mmap",b]].forEach(([m,p])=>{
    s+=`<polyline fill="none" stroke="var(--${m})" stroke-width="2.5" points="${p.map((v,i)=>X(i)+","+Y(v)).join(" ")}"/>`;
    p.forEach((v,i)=>s+=`<circle cx="${X(i)}" cy="${Y(v)}" r="4" fill="var(--${m})"><title>${m} pass ${i+1}: ${(v*1000).toFixed(1)} ms</title></circle>`);
  });
  a.forEach((_,i)=>s+=`<text x="${X(i)}" y="${H-8}" text-anchor="middle">pass ${i+1}</text>`);
  document.getElementById("hot").innerHTML=s+`</svg><p class="muted">${d} dataset, region = ${fmtB(get("hot",d,"read").region_bytes)}</p>`;
})();

// table
const cols=[["test",r=>r.test],["dataset",r=>r.dataset],["method",r=>r.method],
 ["time",r=>METRICS.wall_s.fmt(r.wall_s)],["throughput",r=>METRICS.throughput.fmt(r.throughput,r)],
 ["minor flt",r=>fmtN(r.minor_faults)],["major flt",r=>fmtN(r.major_faults)],
 ["syscalls",r=>fmtN(r.syscalls)],["user CPU",r=>(r.cpu_user_s*1000).toFixed(0)+" ms"],
 ["kernel CPU",r=>(r.cpu_sys_s*1000).toFixed(0)+" ms"],["peak RSS extra",r=>fmtB(val(r,"rss"))],["checksum",r=>r.checksum]];
document.getElementById("tbl").innerHTML="<tr>"+cols.map(c=>`<th>${c[0]}</th>`).join("")+"</tr>"+
  R.map(r=>"<tr>"+cols.map(c=>`<td>${c[1](r)}</td>`).join("")+"</tr>").join("");
</script></body></html>
"""


def build(results: list) -> str:
    os.makedirs(RESULTS_DIR, exist_ok=True)
    out = os.path.join(RESULTS_DIR, "report.html")
    with open(out, "w") as f:
        f.write(TEMPLATE.replace("__DATA__", json.dumps(results)))
    return out


if __name__ == "__main__":
    with open(os.path.join(RESULTS_DIR, "results.json")) as f:
        print(build(json.load(f)))

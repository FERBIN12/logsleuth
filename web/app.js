"use strict";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const worker = new Worker("worker.js");
let nextId = 1; const pending = {};
worker.onmessage = (e) => { const p = pending[e.data.id]; delete pending[e.data.id]; e.data.ok ? p.res(e.data.out) : p.rej(new Error(e.data.error)); };
const call = (cmd, args = {}) => new Promise((res, rej) => { const id = nextId++; pending[id] = { res, rej }; worker.postMessage({ id, cmd, args }); });

const state = { files: {}, truth: null, result: null, verify: null, file: null };
const status = (t, cls = "") => { const s = $("#status"); s.textContent = t; s.className = "pill " + cls; };

// ---------- bundle sources
document.querySelectorAll("#srcTabs button").forEach((b) => b.onclick = () => {
  document.querySelectorAll("#srcTabs button").forEach((x) => x.classList.toggle("on", x === b));
  ["gen", "up", "paste"].forEach((t) => $("#t-" + t).classList.toggle("hidden", t !== b.dataset.t));
});
function setBundle(files, truth) {
  state.files = files; state.truth = truth; state.result = null; state.verify = null;
  state.file = Object.keys(files).sort()[0] || null;
  const n = Object.values(files).reduce((a, t) => a + t.split("\n").filter(Boolean).length, 0);
  $("#bundleInfo").textContent = Object.keys(files).length ? `${Object.keys(files).length} files, ${n} lines loaded${truth ? " (ground truth hidden)" : ""}` : "";
  $("#report").innerHTML = `<h2>Report</h2><p class="hint">Bundle ready. Press Investigate.</p>`;
  $("#verOut").innerHTML = "";
  preset("ghost");
  renderViewer();
}
$("#genBtn").onclick = async () => {
  const g = await call("generate", { seed: +$("#seed").value || 0, fault_type: $("#ftype").value });
  setBundle(g.files, g.truth);
};
$("#files").onchange = async (e) => {
  const files = {};
  for (const f of e.target.files) files[f.name] = await f.text();
  setBundle(files, null);
};
$("#pasteBtn").onclick = () => {
  const name = $("#pname").value.trim() || "pasted.log";
  const files = state.truth ? {} : { ...state.files };
  files[name] = $("#ptext").value;
  setBundle(files, null);
};
document.querySelectorAll("input[name=prov]").forEach((r) => r.onchange = () =>
  $("#byok").classList.toggle("hidden", $("input[name=prov]:checked").value !== "openai"));

// ---------- investigate
$("#runBtn").onclick = async () => {
  if (!Object.keys(state.files).length) { status("load a bundle first", "warn"); return; }
  const provider = $("input[name=prov]:checked").value;
  if (provider === "openai" && !$("#key").value) { status("enter an API key for the LLM agent", "warn"); return; }
  $("#runBtn").disabled = true; status(provider === "openai" ? "LLM agent investigating..." : "investigating...", "busy");
  try {
    state.result = await call("investigate", { files: state.files, provider, model: $("#model").value,
      base_url: $("#burl").value, api_key: $("#key").value, max_steps: +$("#steps").value || 8 });
    status(`done in ${state.result._browser_ms} ms`, "ok");
    renderReport(); renderViewer();
  } catch (e) { status("error: " + e.message, "err"); }
  $("#runBtn").disabled = false;
};

const badge = (st) => `<span class="b ${st}">${st}</span>`;
const lead = (s) => s == null ? "" : `${s.toFixed(1)} s before the first fault`;

function renderReport() {
  const r = state.result, t = state.truth, rc = r.root_cause;
  let h = `<h2>Report <small>${esc(r.provider)} / ${esc(r.model)}</small></h2>`;
  if (rc) {
    const c = rc.claim;
    h += `<div class="root"><div class="lbl">Root cause</div><div class="ft">${esc(c.fault_type)}</div>
      <div>${esc(c.summary)}</div><div class="meta">confidence ${(+c.confidence || 0).toFixed(2)} &middot; earliest evidence ${esc(rc.root_event.id)}, ${lead(rc.lead_s)}</div></div>`;
  } else {
    h += `<div class="root none"><div class="lbl">Root cause</div><div class="ft">no claim survived verification</div><div>LogSleuth would rather say "unknown" than cite lines that are not there.</div></div>`;
  }
  if (t) {
    const ok = rc && rc.claim.fault_type === t.fault_type && (rc.citations || []).some((c) => c.ok && t.root_line_ids.includes(String(c.line_id)));
    h += `<div class="truth ${ok ? "good" : "badt"}">Ground truth: <b>${esc(t.fault_type)}</b> at ${t.root_line_ids.map(esc).join(", ")} &rarr; ${ok ? "correct (type and root line)" : (rc && rc.claim.fault_type === t.fault_type ? "right fault type, but the root line was not cited (top-1 miss)" : "miss")}</div>`;
  }
  const ff = r.first_fault;
  h += `<div class="stats"><div><b>${r.citations_verified}/${r.citations_total}</b>citations verified</div><div><b>${r.tool_calls}</b>tool calls</div>
    <div><b>${r.usage.calls}</b>LLM calls</div><div><b>${r.usage.prompt_tokens + r.usage.completion_tokens}</b>tokens</div>
    <div><b>${r.usage.retries}/${r.usage.json_repairs}</b>retries / JSON repairs</div></div>`;
  if (ff) h += `<p class="hint">First fault (first ERROR or worse, found by a tool): <code>${esc(ff.id)}</code> ${esc(ff.component)}: ${esc(ff.msg)}</p>`;
  const all = [...r.ranked, ...r.consequences, ...r.dropped];
  h += `<h3>Verifier verdicts (${all.length} claims)</h3><table><tr><th>verdict</th><th>claim</th><th>evidence</th><th>why</th></tr>`;
  for (const v of all) {
    h += `<tr><td>${badge(v.status)}</td><td><b>${esc(v.claim.fault_type)}</b><br><span class="hint">${esc(v.claim.summary)}</span></td>
      <td>${(v.citations || []).map((c) => `<code class="${c.ok ? "okc" : "badc"}">${esc(c.line_id)}</code>`).join(" ")}</td><td class="hint">${esc((v.reasons || []).join("; "))}</td></tr>`;
  }
  h += `</table><h3>Evidence timeline</h3><table><tr><th>line</th><th>role</th><th>message</th></tr>`;
  for (const e of r.timeline) h += `<tr><td><a href="#" data-line="${esc(e.id)}">${esc(e.id)}</a></td><td>${esc(e.role)}</td><td>${esc(e.component)}: ${esc(e.msg)}</td></tr>`;
  h += `</table><details><summary>Agent trace: ${r.trace.length} steps, ${r.latency_s}s</summary><table><tr><th>#</th><th>agent</th><th>tool</th><th>args</th><th>ms</th></tr>`;
  for (const s of r.trace) h += `<tr><td>${s.step}</td><td>${esc(s.agent)}</td><td><code>${esc(s.tool)}</code></td><td><code>${esc(JSON.stringify(s.args))}</code>${s.note ? `<br><span class="hint">${esc(s.note)}</span>` : ""}</td><td>${s.ms}</td></tr>`;
  h += `</table></details>`;
  $("#report").innerHTML = h;
  $("#report").querySelectorAll("a[data-line]").forEach((a) => a.onclick = (e) => { e.preventDefault(); jump(a.dataset.line); });
}

// ---------- bundle viewer
function marks() {
  const m = {};
  const add = (id, cls) => { (m[id] ||= new Set()).add(cls); };
  const r = state.result, v = state.verify;
  for (const src of [r, v]) {
    if (!src) continue;
    for (const x of src.ranked || []) for (const c of x.citations) add(c.line_id, c.ok ? "root" : "bad");
    for (const x of [...(src.consequences || []), ...(src.dropped || [])]) for (const c of x.citations || []) if (!c.ok) add(c.line_id, "bad");
    if (src.first_fault) add(src.first_fault.id, "ff");
  }
  if (state.truth && (r || v)) for (const id of state.truth.consequence_line_ids) add(id, "cons");
  return m;
}
function renderViewer() {
  const names = Object.keys(state.files).sort();
  $("#fileTabs").innerHTML = names.map((n) => `<button class="${n === state.file ? "on" : ""}" data-f="${esc(n)}">${esc(n)}</button>`).join("");
  $("#fileTabs").querySelectorAll("button").forEach((b) => b.onclick = () => { state.file = b.dataset.f; renderViewer(); });
  if (!state.file) { $("#viewer").innerHTML = ""; return; }
  const m = marks();
  $("#viewer").innerHTML = state.files[state.file].split("\n").map((ln, i) => {
    const id = `${state.file}:${i + 1}`; const cls = m[id] ? [...m[id]].join(" ") : "";
    return `<div id="L-${esc(id)}" class="ln ${cls}"><span class="no">${i + 1}</span>${esc(ln)}</div>`;
  }).join("");
}
function jump(id) {
  const f = id.split(":").slice(0, -1).join(":");
  if (state.files[f] !== undefined) { state.file = f; renderViewer(); }
  const el = document.getElementById("L-" + id);
  if (el) { el.scrollIntoView({ block: "center", behavior: "smooth" }); el.classList.add("flash"); setTimeout(() => el.classList.remove("flash"), 1500); }
}

// ---------- verifier playground
function lineText(id) {
  const f = id.split(":").slice(0, -1).join(":"), n = +id.split(":").pop();
  return (state.files[f] || "").split("\n")[n - 1] || "";
}
function quoteOf(id) { const t = lineText(id); const k = t.lastIndexOf(": "); return (k > 0 ? t.slice(k + 2) : t).slice(0, 40).trim(); }
function preset(kind) {
  const t = state.truth; const ft = t ? t.fault_type : "disk_full";
  const first = Object.keys(state.files).sort()[0] || "app.log";
  let claim;
  if (kind === "ghost") claim = { fault_type: ft, summary: "the log clearly shows the cause on line 4096", confidence: 0.95, evidence: [{ line_id: `${first}:4096`, quote: "fatal error in planner" }] };
  else if (kind === "misquote") { const id = t ? t.root_line_ids[0] : `${first}:5`; claim = { fault_type: ft, summary: "right line, invented wording", confidence: 0.9, evidence: [{ line_id: id, quote: "segmentation fault in nav2 controller" }] }; }
  else if (kind === "consequence") { const id = t && t.consequence_line_ids.length ? t.consequence_line_ids[t.consequence_line_ids.length - 1] : `${first}:30`; claim = { fault_type: ft, summary: "blames the loudest line, which came after the fault", confidence: 0.9, evidence: [{ line_id: id, quote: quoteOf(id) }] }; }
  else { const id = t ? t.root_line_ids[0] : `${first}:1`; claim = { fault_type: ft, summary: "cites the real root line with an exact quote", confidence: 0.8, evidence: [{ line_id: id, quote: quoteOf(id) }] }; }
  $("#claim").value = JSON.stringify(claim, null, 2);
}
document.querySelectorAll("[data-preset]").forEach((b) => b.onclick = () => preset(b.dataset.preset));
$("#verBtn").onclick = async () => {
  try {
    JSON.parse($("#claim").value);
    state.verify = await call("verify", { files: state.files, claims: $("#claim").value });
    const v = [...state.verify.ranked, ...state.verify.consequences, ...state.verify.dropped][0];
    $("#verOut").innerHTML = v ? `<div class="verdict">${badge(v.status)} ${esc((v.reasons || []).join("; ") || "every citation exists, the quote matches the line, and the evidence comes before the first fault")}</div>` : "";
    renderViewer();
    if (v && v.citations && v.citations[0]) jump(v.citations[0].line_id);
  } catch (e) { $("#verOut").innerHTML = `<div class="verdict"><span class="b dropped">error</span> ${esc(e.message)}</div>`; }
};

// ---------- committed eval runs
async function loadEvals() {
  const runs = ["ollama_qwen2.5-3b_n20_seed1000", "heuristic_n50_seed1000"];
  let h = `<table><tr><th>run</th><th>system</th><th>top-1</th><th>type acc</th><th>citation precision</th><th>latency (s)</th></tr>`;
  for (const name of runs) {
    try {
      const d = await (await fetch(`../docs/runs/${name}.json`)).json(); const s = d.summary;
      const rows = [["LogSleuth agent", s.agent], ["verifier off (ablation)", s.agent_no_verifier], ["single-prompt baseline", s.baseline]];
      for (const [label, x] of rows) if (x) h += `<tr><td><a href="../docs/runs/${name}.md">${esc(name)}</a> (n=${s.n_bundles})</td><td>${label}</td><td>${x.top1_accuracy}</td><td>${x.type_accuracy}</td><td>${x.citation_precision ?? "-"}</td><td>${x.latency_mean_s ?? "-"}</td></tr>`;
    } catch (e) { h += `<tr><td colspan="6">could not load ${esc(name)}</td></tr>`; }
  }
  h += `</table><p class="hint">top-1 = right fault type AND cites a ground-truth root line. The rules agent scores high because its signatures were written for this generator: treat it as an upper bound, not a claim about real logs. The qwen2.5:3b rows are a small local model run on a laptop.</p>`;
  $("#evals").innerHTML = h;
}

// ---------- boot
(async () => {
  loadEvals();
  try {
    const types = await call("init");
    $("#ftype").innerHTML += types.map((t) => `<option>${esc(t)}</option>`).join("");
    status("ready: Python running in your browser", "ok");
    $("#runBtn").disabled = false; $("#verBtn").disabled = false;
    $("#genBtn").click();
  } catch (e) { status("failed to load: " + e.message, "err"); }
})();

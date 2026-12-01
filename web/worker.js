// Web Worker: loads Pyodide + the logsleuth package and runs investigations off the UI thread.
importScripts("https://cdn.jsdelivr.net/pyodide/v0.27.2/full/pyodide.js");
const PKG = ["__init__.py", "ingest.py", "tools.py", "llm.py", "agents.py", "report.py", "faults.py", "eval.py"];
let py = null;

async function boot() {
  py = await loadPyodide();
  py.FS.mkdir("/app"); py.FS.mkdir("/app/logsleuth");
  for (const f of PKG) {
    const r = await fetch(`../logsleuth/${f}`);
    if (!r.ok) throw new Error(`could not fetch logsleuth/${f}`);
    py.FS.writeFile(`/app/logsleuth/${f}`, await r.text());
  }
  const b = await fetch("bridge.py");
  py.FS.writeFile("/app/bridge.py", await b.text());
  py.runPython("import sys; sys.path.insert(0, '/app'); import bridge");
  return JSON.parse(py.runPython("bridge.fault_types()"));
}

const ready = boot();

onmessage = async (ev) => {
  const { id, cmd, args } = ev.data;
  try {
    const types = await ready;
    const bridge = py.pyimport("bridge");
    let out;
    if (cmd === "init") out = types;
    else if (cmd === "generate") out = JSON.parse(bridge.generate(args.seed, args.fault_type || ""));
    else if (cmd === "investigate") {
      const t0 = performance.now();
      out = JSON.parse(bridge.investigate(JSON.stringify(args.files), args.provider, args.model || "",
                                          args.base_url || "", args.api_key || "", args.max_steps || 8));
      out._browser_ms = Math.round(performance.now() - t0);
    }
    else if (cmd === "verify") out = JSON.parse(bridge.verify_claims(JSON.stringify(args.files), args.claims));
    postMessage({ id, ok: true, out });
  } catch (e) {
    postMessage({ id, ok: false, error: String(e && e.message || e) });
  }
};

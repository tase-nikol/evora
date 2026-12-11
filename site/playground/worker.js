// ES-module worker (this Pyodide version has no classic-worker build).
// Runs Pyodide + the real Evora package off the main thread, so a runaway
// scenario can be stopped by terminating the worker.
import { loadPyodide } from "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/pyodide.mjs";

const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/";
const post = (m) => self.postMessage(m);
let py, harness;

async function init() {
  post({ t: "status", text: "Loading Python runtime (first visit downloads about 10 MB)…" });
  py = await loadPyodide({ indexURL: PYODIDE });
  await py.loadPackage(["pydantic", "anyio"]);
  post({ t: "status", text: "Loading Evora…" });
  const bundle = await (await fetch("evora-src.json")).json();
  for (const [path, src] of Object.entries(bundle)) {
    const full = "/pg/" + path;
    py.FS.mkdirTree(full.slice(0, full.lastIndexOf("/")));
    py.FS.writeFile(full, src);
  }
  const h = await (await fetch("harness.py")).text();
  py.FS.writeFile("/pg/playground_harness.py", h);
  py.runPython("import sys; sys.path.insert(0, '/pg')");
  harness = py.pyimport("playground_harness");
  harness.EMIT = (s) => post({ t: "ev", data: s });
  py.setStdout({ batched: (s) => post({ t: "out", text: s }) });
  py.setStderr({ batched: (s) => post({ t: "out", text: s, err: true }) });
  post({ t: "ready" });
}

self.onmessage = async (e) => {
  if (e.data.t !== "run") return;
  try {
    await harness.run(e.data.code);
  } catch (err) {
    post({ t: "ev", data: JSON.stringify({ t: "error", where: "runtime", ms: 0, text: String(err) }) });
    post({ t: "ev", data: JSON.stringify({ t: "done", ms: 0 }) });
  }
};

init().catch((err) => post({ t: "fatal", text: String(err) }));

// Exercise the shipped main process, preload, renderers, Python graph and
// SSE stream. Only the model is a fixture. No installed provider, desktop
// captures, user profile, API keys, real projects or network service needed.
"use strict";
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const electron = require("electron");
const app = path.resolve(__dirname, "..");
const source = "def average(values):\n    return sum(values) / len(values)\n\nprint(average([]))\n";
const reply = JSON.stringify({
  summary: "Startup passes an empty list to average.",
  root_cause: "The denominator is zero for the empty list.",
  confidence: "high",
  findings: [{
    title: "Division by zero", file_path: "main.py", start_line: 1, end_line: 2,
    explanation: "An empty list has length zero.", evidence: "The startup call passes [].",
  }],
  recommended_fix: {
    description: "Handle empty input before dividing.",
    diff: "--- a/main.py\n+++ b/main.py\n@@ -1,2 +1,4 @@\n def average(values):\n+    if not values:\n+        return 0\n     return sum(values) / len(values)\n",
  },
});

function listen(server) {
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve(server.address().port));
  });
}

async function run() {
  const parent = fs.realpathSync(os.tmpdir());
  const temp = fs.mkdtempSync(path.join(parent, "trace-smoke-"));
  const project = path.join(temp, "metrics");
  const profile = path.join(temp, "profile");
  let readSource = false;
  let sentImage = false;
  const provider = http.createServer(async (req, res) => {
    if (req.url !== "/v1/chat/completions") {
      res.writeHead(404).end();
      return;
    }
    let body = "";
    for await (const chunk of req) body += chunk;
    readSource ||= body.includes("return sum(values) / len(values)");
    sentImage ||= body.includes('"image_url"');
    if (JSON.parse(body).stream) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      // Give the second stream subscriber time to join (the CLI also tests
      // replay on completion). Each chunk is a real provider SSE frame.
      for (const content of reply.match(/.{1,100}/g)) {
        res.write("data: " + JSON.stringify({ choices: [{ delta: { content } }] }) + "\n\n");
        await new Promise((resolve) => setTimeout(resolve, 40));
      }
      res.end("data: [DONE]\n\n");
    } else {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ choices: [{ message: { role: "assistant", content: reply } }] }));
    }
  });
  try {
    fs.mkdirSync(profile);
    fs.mkdirSync(project);
    fs.writeFileSync(path.join(project, "main.py"), source);
    fs.writeFileSync(path.join(project, "pyproject.toml"), '[project]\nname = "metrics"\nversion = "1.0.0"\n');
    const url = "http://127.0.0.1:" + await listen(provider);
    const reservation = net.createServer();
    const port = await listen(reservation);
    await new Promise((resolve) => reservation.close(resolve));
    const env = {
      ...process.env, TRACE_PROVIDER: "openai-compatible", TRACE_MODEL: "trace-fixture",
      TRACE_API_BASE: url + "/v1", OLLAMA_HOST: url, OLLAMA_API_KEY: "",
      TRACE_HISTORY_DIR: path.join(temp, "history"), TRACE_HISTORY: "1",
      TRACE_BIND_HOST: "127.0.0.1", TRACE_ALLOW_TESTS: "0", TRACE_ALLOW_FILE_EDITS: "1",
      PYTHONUTF8: "1", NO_PROXY: "127.0.0.1,localhost",
    };
    delete env.ELECTRON_RUN_AS_NODE;
    const child = spawn(electron, [app, "--smoke", "--project-dir", project,
      "--user-data-dir", profile, "--backend-port", String(port)],
    { cwd: app, env, windowsHide: true, stdio: "inherit" });
    const timer = setTimeout(() => child.kill(), 60000);
    try {
      const code = await new Promise((resolve, reject) => {
        child.once("error", reject);
        child.once("close", resolve);
      });
      assert.equal(code, 0, "desktop smoke failed or timed out");
    } finally { clearTimeout(timer); }
    assert.equal(readSource, true, "the model received evidence from the selected project");
    assert.equal(sentImage, false, "no screenshots in the fixture");
    assert.equal(fs.readFileSync(path.join(project, "main.py"), "utf8"), source, "no edits without opt-in");
  } finally {
    provider.closeAllConnections();
    provider.close();
    if (path.dirname(temp) === parent && /^trace-smoke-[\w-]+$/.test(path.basename(temp))) {
      fs.rmSync(temp, { recursive: true, force: true, maxRetries: 4 });
    }
  }
}

run().catch((error) => { console.error(error); process.exitCode = 1; });

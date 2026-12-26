// One trusted wrapper per command. Only the broker retains remembered grants.
import fs from "node:fs";
import net from "node:net";
import { spawn } from "node:child_process";
import { SandboxManager, SandboxRuntimeConfigSchema } from "@anthropic-ai/sandbox-runtime";

const pendingReviews = new Set();
function ask(broker, context, request) {
  return new Promise(resolve => {
    const client = net.createConnection({path: broker.socket});
    let data = "", done = false;
    function finish(answer) {
      if (done) return;
      done = true;
      clearTimeout(deadline);
      pendingReviews.delete(fail);
      client.destroy();
      resolve(answer);
    }
    const fail = () => finish({allow:false, reason:"review unavailable"});
    // An interactive auto-review may need both the API budget and a local confirmation.
    const budget = (broker.reviewer === "ask" ? 0 : broker.review_timeout_ms) +
      (broker.interactive ? 51000 : 2000);
    const deadline = setTimeout(fail, budget);
    pendingReviews.add(fail);
    client.setEncoding("utf8");
    client.on("error", fail).on("end", fail);
    client.on("connect", () => {
      const {token, reviewer, project, selection} = broker;
      client.write(JSON.stringify({token, reviewer, project, selection, context, request}) + "\n");
    });
    client.on("data", chunk => {
      data += chunk;
      if (data.length > 1024) return fail();
      if (!data.endsWith("\n")) return;
      try { finish(JSON.parse(data)); } catch { fail(); }
    });
  });
}

const usage = new Map();
async function main() {
  if (process.platform !== "darwin") throw new Error("macOS only");
  const file = process.argv[2];
  const {config, command, broker, context, extra, terminal} = JSON.parse(fs.readFileSync(file, "utf8"));
  fs.unlinkSync(file);
  async function review(request) {
    const reply = await ask(broker, context, request);
    const ok = reply?.allow === true && reply?.reason === "approved";
    process.stderr.write((broker.reviewer === "ask" ? "[Freehand · 询问我] " : "[Freehand · 替我决定] ") + request.kind + " " +
      (ok ? "approved" : "refused: " + (reply?.reason || "invalid decision")) + "\n");
    return ok;
  }
  if (extra) {
    if (!(await review(extra))) return 126;
    const stat = fs.lstatSync(extra.path);
    if (!stat.isFile() || stat.nlink !== 1 || fs.realpathSync(extra.path) !== extra.path)
      throw new Error("file changed during review");
    config.filesystem.allowRead.push(extra.path);
    if (extra.kind === "file_write") config.filesystem.allowWrite.push(extra.path);
  }
  const checkNetwork = ({host, port}) => {
    host = host.toLowerCase();
    // Unreviewable, local, literal and non-web targets stay denied.
    if (terminal || extra || ![80,443].includes(port) || net.isIP(host) ||
        host.length > 253 || !/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/.test(host) ||
        /\.(?:localhost|local|internal|lan|home)$/.test(host)) return Promise.resolve(false);
    const key = host + ":" + port;
    if (usage.has(key)) return usage.get(key);
    if (usage.size >= 8) return Promise.resolve(false);
    const pending = review({kind:"network", host, port}).catch(() => false);
    usage.set(key, pending);
    return pending;
  };
  try {
    await SandboxManager.initialize(SandboxRuntimeConfigSchema.parse(config), checkNetwork);
    const wrapped = await SandboxManager.wrapWithSandbox(command, "/bin/bash");
    const child = spawn("/bin/sh", ["-c", wrapped], {stdio:"inherit", shell:false});
    const code = await new Promise((resolve, reject) => {
      child.once("error", reject);
      child.once("exit", (code, signal) => resolve(code ?? (signal ? 128 : 126)));
    });
    return code;
  } finally {
    // A client such as curl can time out while its proxy request is still
    // waiting for approval. Close the broker sockets before draining the proxy.
    for (const cancel of pendingReviews) cancel();
    await SandboxManager.reset();
  }
}
try { process.exitCode = await main(); }
catch (e) {
  console.error("[Freehand] Sandbox failed. Command refused.", e?.code || e?.name || "error");
  process.exitCode = 126;
}

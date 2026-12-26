// Run this contract check after each manual upstream merge. No Electron or browser is required.
const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const crypto = require("node:crypto");
const read = name => fs.readFileSync(path.join(__dirname, "..", name), "utf8");
const origin = "http://127.0.0.1:13579";
const install = new vm.Script("(" + read("ui/bridge.js") + ")(config)");

function start({ frame = false, badProof = false, url = origin, failWrite = false } = {}) {
  const calls = [], downloads = [], events = {}, capture = {}, sessionStorage = new Map();
  sessionStorage.setItem = sessionStorage.set;
  sessionStorage.removeItem = sessionStorage.delete;
  const document = { body: {}, getElementById: () => null, querySelector: () => null };
  const config = { origin, token:crypto.randomUUID(), proof:crypto.randomUUID(), challenge:crypto.randomUUID(),
    lease:crypto.randomUUID() };
  const window = {
    freehandAuthHeaders: () => ({}),
    __TAURI_INTERNALS__: { invoke: async (command, args) => {
      assert.equal(command, "desktop");
      assert.equal(args.lease, config.lease);
      calls.push(args.op);
      if (args.op === "download") downloads.push(args.data);
      if (args.op === "saveUIState" && failWrite) throw new Error("no space");
      return args.op === "lastFolder" ? null : true;
    } },
    addEventListener: (name, fn, options) => { (options === true ? capture : events)[name] = fn; }
  };
  window.top = frame ? {} : window;
  const ctx = { window, config, location:new URL(url), sessionStorage, document,
    history:{replaceState(){},pushState(){}}, Element:class {}, draftKey:() => "draft",
    URL: class extends URL {}, HTMLAnchorElement:class {}, view:{ overview:{} }, Blob,
    FileReader:class {
      async readAsDataURL(blob) {
        const bytes = Buffer.from(await blob.arrayBuffer());
        this.result = "data:application/octet-stream;base64," + bytes.toString("base64");
        this.onload();
      }
    },
    XMLHttpRequest:class {
      open(method, url, async) {
        assert.equal(method, "GET");
        assert.equal(url, "/api/desktop-proof?challenge=" + config.challenge);
        assert.equal(async,false);
      }
      send() { this.status=200; this.responseText=badProof ? "" : config.proof; }
    } };
  ctx.URL.createObjectURL = () => "blob:" + crypto.randomUUID();
  ctx.URL.revokeObjectURL = () => {};
  install.runInNewContext(ctx);
  return { window, events, calls, capture, ctx, downloads, sessionStorage, bridge:window.freehandDesktop };
}

test("Tauri matches the upstream preload property and method surface", async () => {
  let upstream;
  const contextBridge = { exposeInMainWorld(name, value) {
    assert.equal(name,"freehandDesktop");
    upstream=value;
  } };
  vm.runInNewContext(read("../desktop/preload.js"), {
    require(name) { assert.equal(name,"electron"); return {contextBridge}; }, process:{ platform:"darwin" }
  });
  const {bridge,window,events,sessionStorage,calls} = start();
  assert.deepEqual(Object.keys(bridge).sort(),Object.keys(upstream).sort());
  for (const key in upstream) assert.equal(typeof bridge[key],typeof upstream[key],key);
  assert.ok(Object.isFrozen(bridge));
  assert.equal(bridge.platform,"darwin");
  assert.equal(bridge.pathFor({path:"/unselected"}),"");
  assert.equal(await bridge.thumbnailFor({path:"/unselected"}),"");
  events.DOMContentLoaded();
  assert.equal(sessionStorage.size,0);
  assert.equal(await bridge.lastFolder(),null);
  assert.equal((await bridge.checkUpdates()).message.includes("手动"),true);
  const actions = [];
  bridge.onCommand((name,value) => actions.push([name,value]));
  window.__freehandDispatch("menu",{name:"workbench",value:"files"});
  assert.deepEqual(actions,[["workbench","files"]]);
  assert.deepEqual(calls,["ready","lastFolder"]);
});

test("unverified origins, frames, non-root paths and mismatched service proofs receive nothing", () => {
  for (const options of [{url:"https://example.invalid"},{frame:true},{badProof:true},
    {url:origin+"/preview"},{url:origin+"/?other"},{url:"http://127.0.0.1:13578"}]) {
    const { bridge, calls, sessionStorage, window } = start(options);
    assert.equal(bridge,undefined);
    assert.equal(window.freehandDecisionKey, undefined);
    assert.equal(sessionStorage.size,0);
    assert.deepEqual(calls,[]);
  }
});

function keySettings(responses) {
  const { window } = start();
  const requests = [];
  window.__TAURI_INTERNALS__.invoke = async (command, {op, data}) => {
    assert.equal(command, "desktop");
    requests.push([op, data]);
    const response = responses.shift();
    if (response instanceof Error) throw response;
    return response;
  };
  const el = (tag, cls, text) => ({
    tag, textContent: text, dataset: {}, setAttribute() {},
    addEventListener(name, handler) { this[name] = handler; }
  });
  const note = {};
  let row;
  window.freehandDecisionKey({ append() {} }, el, (title, detail, status, button) => {
    note.textContent = detail;
    row = { title, status, button, dataset: {}, isConnected: true, querySelector: () => note };
    return row;
  });
  return {row, note, requests};
}

test("native add and replace never send the key through IPC, including on cancellation", async () => {
  const {row, requests} = keySettings([false, true, false, true, true]);
  assert.equal(row.button.disabled, true);
  await new Promise(setImmediate);
  assert.equal(row.status.textContent, "未配置");
  assert.equal(row.button.textContent, "添加密钥…");
  await Promise.all([row.button.click(), row.button.click()]);
  assert.equal(row.status.textContent, "已配置");
  assert.equal(row.button.textContent, "更换密钥…");
  await row.button.click();
  assert.equal(row.status.textContent, "已配置");
  await row.button.click();
  assert.deepEqual(requests, ["decisionKeyStatus", "decisionKeyEdit", "decisionKeyEdit",
    "decisionKeyStatus", "decisionKeyEdit"].map(op => [op, null]));
});

test("status errors offer retry and a failed edit keeps the existing configuration", async () => {
  const {row, note, requests} = keySettings([new Error("locked"), true, new Error("write failed"), true]);
  await new Promise(setImmediate);
  assert.equal(row.status.textContent, "无法读取");
  assert.equal(row.button.textContent, "重新检查");
  await row.button.click();
  assert.equal(row.button.textContent, "更换密钥…");
  await row.button.click();
  assert.equal(row.status.textContent, "已配置");
  assert.match(note.textContent, /未能保存/);
  row.isConnected = false;
  await row.button.click();
  assert.deepEqual(requests.map(([op]) => op),
    ["decisionKeyStatus", "decisionKeyStatus", "decisionKeyEdit", "decisionKeyStatus"]);
});

test("the recovery queue keeps newer writes before stale acknowledgments", async () => {
  const { bridge, calls } = start();
  await Promise.all([bridge.saveUIState({next:"a"}),bridge.saveUIState({next:"b"}),bridge.ackUIState({next:"a"})]);
  assert.deepEqual(calls,["saveUIState","saveUIState","ackUIState"]);
});

test("the attachment picker intercepts one real click before the upstream input opens", () => {
  const {capture, ctx, calls} = start();
  const target = new ctx.Element();
  target.closest = selector => selector === "#attach";
  for (const isTrusted of [false,true]) {
    let stopped = false, prevented = false;
    capture.click({target, isTrusted, stopImmediatePropagation(){stopped=true;}, preventDefault(){prevented=true;}});
    assert.ok(stopped && prevented);
    assert.equal(calls.length, Number(isTrusted));
  }
  assert.deepEqual(calls,["pickFiles"]);
});

test("an immediately revoked draft export still reaches the native save panel once", async () => {
  const {ctx, downloads} = start();
  const link = new ctx.HTMLAnchorElement();
  link.hasAttribute = k => k === "download";
  link.download = "导出.json";
  link.href = ctx.URL.createObjectURL(new Blob(["样例"]));
  link.click();
  ctx.URL.revokeObjectURL(link.href);
  link.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(downloads.length,1);
  assert.equal(downloads[0].name,link.download);
  assert.equal(Buffer.from(downloads[0].contents,"base64").toString(),"样例");
});

test("a failed backup plus an offline daemon keep unsent changes in the current window", async () => {
  const { bridge, calls, window } = start({failWrite:true});
  window.freehandStorage = {flush: async () => false};
  await assert.rejects(bridge.saveUIState({next:"draft"}), /no space/);
  await assert.rejects(bridge.restartService(), /无法备份草稿/);
  await window.__freehandDispatch("flush");
  assert.deepEqual(calls,["saveUIState","keepOpen"]);
});

test("a local backup is sufficient for offline recovery and quitting", async () => {
  const { bridge, calls, window } = start();
  window.freehandStorage = {flush: async () => false};
  await bridge.saveUIState({next:"draft"});
  await window.__freehandDispatch("reconnect");
  await window.__freehandDispatch("flush");
  assert.deepEqual(calls,["saveUIState","restart","close"]);
});

test("the packaged build tracks the fork version", () => {
  const app = JSON.parse(read("tauri.conf.json"));
  const metadata = JSON.parse(read("../desktop/package.json"));
  assert.equal(app.version,metadata.version);
  assert.equal(read("Cargo.toml").match(/^version = "([^"]+)"/m)[1],metadata.version);
});

const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.join(__dirname, "..");
const read = (filename) => fs.readFileSync(path.join(root, filename), "utf8");
const source = read("src/freehand/web/app.js");
const menuCode = source.slice(source.indexOf("const commandModes ="), source.indexOf("function drawModel()"));

function fixture() {
  const view = { state: null, session: null, overview: { permission_mode: "auto" }, cwd: "demo" };
  const messages = [], calls = [];
  const el = (tag, cls, text) => ({
    tag, cls, text, children: [], dataset: {}, attrs: {},
    setAttribute(key, value) { this.attrs[key] = value; },
    append(...kids) { this.children.push(...kids); },
    replaceChildren(...kids) { this.children = kids; },
  });
  const chip = el("button");
  const page = {
    view, el, chip, messages, calls, $: id => { assert.equal(id, "permissions"); return chip; },
    icon: name => name, atWork: state => state?.busy, toast: msg => messages.push(msg),
    ensureSession: async () => { view.session = "chat"; return true; },
    setState: s => { view.state = s; page.drawPermissions(); },
    at: endpoint => "/"+view.session+"/"+endpoint,
    api: async (url, body) => { calls.push([url, body.mode]); return {state: {permission_mode: body.mode}}; },
    popMenu(anchor, rows, cls) {
      assert.equal(anchor, chip);
      assert.equal(cls, "permissions-menu");
      page.rows = rows;
      page.buttons = rows.map(() => el("button"));
      return {setAttribute() {}, querySelectorAll: () => page.buttons};
    },
  };
  vm.runInNewContext(menuCode, page);
  page.drawPermissions();
  return page;
}

test("normal startup opens the workbench without asking for a permission mode", () => {
  const main = read("desktop/main.js");
  const startup = main.slice(main.indexOf("app.whenReady()"), main.indexOf("const recoveryPath"));
  assert.match(startup, /await launchWithRecovery\(\)/);
  assert.doesNotMatch(startup, /selectPermissions|showMessageBox|permissionArgs/);
  const html = read("src/freehand/web/index.html");
  assert.match(html, /<form id="composer"[^]*?id="permissions"[^]*?id="model"[^]*?<\/form>/);
});

test("default and menu selection are visible and do not start a chat on open", async () => {
  const p = fixture();
  assert.equal(p.chip.children[1], "替我决定");
  assert.equal(p.rows, undefined);
  p.pickPermissions();
  assert.equal(p.view.session, null);
  assert.deepEqual(Array.from(p.buttons, b => b.attrs["aria-checked"]), ["false", "true", "false"]);
  assert.deepEqual(Array.from(p.rows, r => r[0].children[0].text), ["询问我", "替我决定", "完全访问"]);
  await p.rows[1][1]();
  assert.equal(p.calls.length, 0);
  await p.rows[0][1]();
  assert.deepEqual(p.calls, [["/chat/permissions", "ask"]]);
  assert.equal(p.chip.children[1], "询问我");
});

test("a stale menu cannot change another chat, a busy chat can switch in place", async () => {
  const p = fixture();
  p.pickPermissions();
  p.view.session = "chat";
  await p.rows[2][1]();
  assert.equal(p.calls.length, 0);
  p.view.state = {busy: true, permission_mode: "auto"};
  p.pickPermissions();
  await p.rows[2][1]();
  assert.deepEqual(p.calls, [["/chat/permissions", "full"]]);
  assert.equal(p.view.state.busy, true);
});

test("failed full access keeps the prior state until the backend confirms a change", async () => {
  const p = fixture();
  p.api = async () => { throw Error("cancel"); };
  p.pickPermissions();
  await p.rows[2][1]();
  assert.equal(p.chip.dataset.mode, "auto");
  p.setState({permission_mode: "full"});
  assert.equal(p.chip.dataset.mode, "full");
  assert.equal(p.chip.children[0], "accessAlert");
});

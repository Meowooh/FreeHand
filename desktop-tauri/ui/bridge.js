function install(config) {
  "use strict";
  const { origin, challenge, proof, lease } = config;
  if (window !== window.top || location.origin !== origin || location.pathname !== "/" || location.search) return;
  // The URL never carries the bearer. Verify the daemon in this document
  // before making either the bridge or the short bootstrap handoff available.
  const check = new XMLHttpRequest();
  check.open("GET", "/api/desktop-proof?challenge=" + challenge, false);
  check.send();
  if (check.status !== 200 || check.responseText !== proof) return;
  sessionStorage.setItem("freehandAuthToken", config.token);
  config.token = "";
  const call = (op, data = null) => window.__TAURI_INTERNALS__.invoke("desktop", { lease, op, data });
  const report = message => {
    if (typeof toast === "function") toast(String(message || "操作失败"));
  };
  const fire = (op, data) => call(op, data).catch(report);
  const selected = new WeakMap();
  const commands = new Set();
  let writing = Promise.resolve(), backupFailed = false;
  function queue(op, data) {
    const request = writing.then(() => call(op, data));
    writing = request.catch(() => { backupFailed = true; });
    return request;
  }

  let reconnecting = false;
  async function restart(stop) {
    if (reconnecting) throw Error("正在重连本地服务。");
    reconnecting = true;
    try {
      document.body.inert = true;
      if (typeof keepDraft === "function") keepDraft();
      if (typeof saveDrafts === "function") saveDrafts();
      const synced = await window.freehandStorage?.flush();
      await writing;
      if (synced === false && backupFailed) throw Error("无法备份草稿，请保持窗口开启并导出草稿。");
      return await call("restart", { stop, session: location.hash.slice(1) });
    } catch (err) {
      throw err instanceof Error ? err : new Error(String(err));
    } finally {
      reconnecting = false;
      document.body.inert = false;
    }
  }

  const desktop = {
    platform: "darwin",
    pickFolder: () => call("pickFolder"),
    lastFolder: () => call("lastFolder"),
    rememberFolder: folder => { fire("rememberFolder", folder === null ? null : String(folder)); },
    setShortcuts: keys => call("setShortcuts", keys),
    saveAs: name => call("saveAs", String(name)),
    saveUIState: changes => queue("saveUIState", changes),
    ackUIState: changes => queue("ackUIState", changes),
    checkUpdates: () => Promise.resolve({ message: "此版本通过个人仓库手动更新。" }),
    restartService: () => restart(true),
    attention: () => { fire("attention"); },
    focus: () => { fire("focus"); },
    notify: (title, body, id, look) => {
      fire("notify", { title: String(title || "").slice(0, 200), body: String(body || "").slice(0, 500),
        id: String(id || ""), lang: String(look?.lang || "").slice(0, 16), dark: !!look?.dark, ok: !!look?.ok });
    },
    onCommand: listener => { if (typeof listener === "function") commands.add(listener); },
    pathFor: file => selected.get(file)?.path || "",
    thumbnailFor: async file => {
      const entry = selected.get(file);
      return entry && !entry.raw ? call("thumbnail", entry.id).catch(() => "") : "";
    }
  };
  Object.defineProperty(window, "freehandDesktop", { value: Object.freeze(desktop) });

  // This fork-only settings row is outside the upstream preload contract. Even
  // the save action accepts no key from JavaScript and returns only a boolean.
  function decisionKey(pane, el, card) {
    const status = el("span", "value", "检查中…");
    status.setAttribute("role", "status");
    status.title = "仅检查本机钥匙串，不验证 API 权限或额度。";
    const button = el("button", "btn", "添加密钥…");
    button.type = "button";
    const detail = "仅供「替我决定」使用，密钥保存在本机钥匙串。";
    const row = card("Decision API Key", detail, status, button);
    const note = row.querySelector(".what span");
    pane.append(el("h3", "", "命令审批"), row);
    function display(configured, message = detail) {
      row.dataset.decisionKey = configured ? "configured" : "missing";
      status.className = configured ? "has" : "value";
      status.textContent = configured ? "已配置" : "未配置";
      button.textContent = configured ? "更换密钥…" : "添加密钥…";
      button.setAttribute("aria-label", configured ? "更换 Decision API Key" : "添加 Decision API Key");
      note.textContent = message;
      button.disabled = false;
    }
    async function check(message) {
      button.disabled = true;
      try {
        const configured = await call("decisionKeyStatus");
        if (typeof configured !== "boolean") throw Error();
        display(configured, message);
      } catch {
        row.dataset.decisionKey = "unavailable";
        status.className = "value";
        status.textContent = "无法读取";
        note.textContent = "请检查 Mac 钥匙串是否已解锁。";
        button.textContent = "重新检查";
        button.setAttribute("aria-label", "重新检查 Decision API Key");
        button.disabled = false;
      }
    }
    button.addEventListener("click", async () => {
      if (button.disabled || !row.isConnected) return;
      if (row.dataset.decisionKey === "unavailable") return check();
      button.disabled = true;
      try {
        const saved = await call("decisionKeyEdit");
        if (saved === true) {
          display(true, "密钥已保存。若自动审批已暂停，请在会话中重新选择「替我决定」。");
        } else {
          await check();
        }
      } catch (error) {
        // The native command returns local, fixed messages only.
        await check(typeof error === "string" ? error : "未能保存密钥，请重试。");
      }
    });
    check();
  }
  Object.defineProperty(window, "freehandDecisionKey", { value: decisionKey });

  // Keep Freehand's attachment classifier, limits and draft ownership. The
  // renderer can never request a native read by passing an arbitrary path.
  async function receive(entries, pathsOnly = false) {
    if (typeof attach !== "function" || document.querySelector("dialog[open]")) return;
    const key = draftKey();
    const files = [];
    let bytes = 0;
    for (const entry of entries) {
      const { name, size, type, raw } = entry;
      let file = { name, size, type };
      if (raw || pathsOnly) file = { name: "local-file", size, type: "application/octet-stream" };
      else {
        const image = /^image\/(png|jpeg|gif|webp)$/.test(type);
        const text = !/^image\//.test(type) && isText(file);
        if ((image && size <= (view.overview?.image_input_max || 20e6)) || (text && size <= TEXT_MAX)) {
          bytes += size;
          if (bytes > 64e6) throw Error("单次附件超过 64 MB，请分批添加。");
          const contents = atob(await call("read", entry.id));
          file = new File([Uint8Array.from(contents, c => c.charCodeAt(0))], name, { type });
        }
      }
      if (draftKey() !== key) throw Error("会话已切换，请重新添加附件。");
      selected.set(file, entry);
      files.push([file, pathsOnly || raw]);
    }
    // Feed contiguous groups to the existing handler so it performs one
    // drawing pass and one path insertion even on a large multi-file drop.
    for (let start = 0; start < files.length;) {
      const raw = files[start][1];
      let end = start + 1;
      while (end < files.length && files[end][1] === raw) end++;
      attach(files.slice(start, end).map(pair => pair[0]), raw);
      start = end;
    }
    document.getElementById("input")?.focus();
  }

  function drag(active) {
    document.getElementById("composer")?.classList.toggle("drop", active);
  }
  const dispatch = async (event, data) => {
    switch (event) {
      case "menu": for (const fn of commands) fn(data.name, data.value); break;
      case "drag": drag(data); break;
      case "drop": drag(false); await receive(data.files, data.pathsOnly); break;
      case "warning": report(data); break;
      case "reconnect": await restart(false); break;
      case "restart": await restart(true); break;
      case "flush":
        if (typeof keepDraft === "function") keepDraft();
        if (typeof saveDrafts === "function") saveDrafts();
        await writing;
        if (backupFailed) {
          await call("keepOpen");
          if (await window.freehandStorage?.flush() !== true) {
            report("草稿未能同步或备份，已取消关闭。请先导出草稿。");
            return;
          }
          backupFailed = false;
          report("草稿已重新同步，可以关闭窗口。");
          return;
        }
        await call("close", location.hash.slice(1));
        break;
      case "reload": await restart(false); break;
    }
  };
  Object.defineProperty(window, "__freehandDispatch", {
    value: (event, data) => dispatch(event, data).catch(err => report(err.message || err))
  });

  const remember = () => fire("session", location.hash.slice(1));
  for (const name of ["pushState", "replaceState"]) {
    const original = history[name].bind(history);
    history[name] = (...args) => { original(...args); remember(); };
  }
  window.addEventListener("hashchange", remember);
  window.addEventListener("mousedown", event => {
    if (!event.isTrusted || event.button !== 0 || !(event.target instanceof Element)) return;
    if (event.target.closest("button, input, a, select, h1, textarea, [contenteditable], [role=button]")) return;
    if (event.target.closest(".drag, #head, #drawer > header") && !document.querySelector("dialog[open],body>.pop")) {
      event.preventDefault();
      fire(event.detail === 2 ? "zoomWindow" : "drag");
    }
  }, true);

  // Capture before app.js opens its hidden file input. A bubble listener
  // would show both WebKit's panel and the native picker for the same click.
  window.addEventListener("click", event => {
    if (!(event.target instanceof Element) || !event.target.closest("#attach")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!event.isTrusted) return;
    const key = draftKey();
    call("pickFiles").then(files => key === draftKey() ? receive(files) : report("会话已切换，请重新添加附件。"))
      .catch(err => report(err.message || err));
  }, true);

  window.addEventListener("click", event => {
    if (!(event.target instanceof Element)) return;
    const link = event.target.closest("a[href]");
    if (!link || link.hasAttribute("download")) return;
    const u = new URL(link.href, location.href);
    if (u.origin === origin || !["https:", "http:"].includes(u.protocol)) return;
    // Local file references and the markdown link handler get first refusal.
    if (event.isTrusted && !event.defaultPrevented) {
      event.preventDefault();
      fire("open", u.href);
    }
  });
  window.open = url => { if (url) fire("open", String(url)); return null; };

  // An object URL is temporary. Capture the Blob before a detached download
  // anchor can revoke it (e.g. workbench's draft export).
  const objects = new Map();
  const create = URL.createObjectURL.bind(URL), revoke = URL.revokeObjectURL.bind(URL);
  URL.createObjectURL = object => {
    const url = create(object);
    if (object instanceof Blob) objects.set(url, object);
    return url;
  };
  URL.revokeObjectURL = url => { objects.delete(url); revoke(url); };
  const click = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    if (!this.hasAttribute("download")) return click.call(this);
    const blob = objects.get(this.href);
    if (!blob && !this.href.startsWith("data:")) return report("无法保存此下载。");
    if ((blob?.size || 0) > 64e6) return report("下载超过 64 MB。");
    const name = this.download || "artifact";
    const save = data => fire("download", { name, contents: data.slice(data.indexOf(",") + 1) });
    if (blob) {
      const reader = new FileReader();
      reader.onload = () => save(reader.result);
      reader.onerror = () => report("读取下载失败。");
      reader.readAsDataURL(blob);
    } else if (/^data:[^,]*;base64,/.test(this.href)) save(this.href);
    else report("不支持此下载格式。");
  };

  window.addEventListener("DOMContentLoaded", () => {
    sessionStorage.removeItem("freehandAuthToken");
    // Keep development servers in the browser. Only the isolated document
    // viewer and ticketed PDF route pass the native navigation policy.
    if (typeof MutationObserver === "function") {
      new MutationObserver(records => {
        for (const change of records) {
          const stage = change.target;
          if (!stage.classList?.contains("preview-stage")) continue;
          const frame = stage.querySelector("iframe.dev-preview");
          if (!frame) continue;
          const chinese = document.documentElement.lang.startsWith("zh");
          const open = document.createElement("button");
          open.className = "btn ink";
          open.type = "button";
          open.textContent = chinese ? "在浏览器打开开发服务" : "Open development server in browser";
          open.addEventListener("click", () => fire("open", frame.src));
          stage.replaceChildren(open);
          const hint = stage.parentElement.querySelector(".preview-problem");
          if (hint) hint.textContent = chinese ? "开发服务将在系统浏览器中打开，无法使用桌面权限。"
            : "Development servers open in your browser without desktop permissions.";
        }
      }).observe(document.body, { subtree:true, childList:true });
    }
    const started = Date.now();
    const ready = () => {
      if (typeof view !== "undefined" && view.overview && typeof window.freehandAuthHeaders === "function") {
        fire("ready");
      } else if (Date.now() - started > 15000) fire("startupFailed");
      else setTimeout(ready, 60);
    };
    ready();
  }, { once: true });
}

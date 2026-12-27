(async () => {
  const checks = window.__checks = {};
  const folder = await desktop.lastFolder();
  if (!folder?.endsWith("/project")) return;
  try {
    await window.__TAURI_INTERNALS__.invoke("desktop", { op:"lastFolder", data:null, lease:"" });
    return;
  } catch { checks.ipc = true; }
  checks.startedVisible = !document.hidden;
  // The turn footer disappears or moves above the reply when work folds.
  // Wait out WebKit's actual pacing and animations before checking either case.
  // An occluded WKWebView stops requesting display frames altogether. Only the
  // disposable test window needs a clock while hidden. Keep the real pacer,
  // DOM layout and scroll assertions, and use normal frames whenever visible.
  const frameDone = () => new Promise(resolve => {
    const done = () => { delete window.__hiddenFrame; resolve(); };
    const id = requestAnimationFrame(done);
    window.__hiddenFrame = () => {
      if (!document.hidden) return;
      cancelAnimationFrame(id);
      if (pacer) {
        cancelAnimationFrame(pacer);
        paceFrame(performance.now());
      }
      done();
    };
  });
  for (const reading of [false, true]) {
    drawHistory([{type:"user", n:0, text:"Earlier"}, {type:"assistant", text:"Previous.\n\n".repeat(40)},
      {type:"turn_end", status:"done"}]);
    show({type:"user", n:1, text:"Latest"});
    show({type:"model_call"});
    if (reading) {
      show({type:"tool_start", name:"bash", args:{command:"echo ready"}});
      show({type:"tool_end", ok:true, output:"ready"});
      show({type:"model_call"});
    }
    show({type:"text", delta:"正文\n\n".repeat(24)});
    show({type:"block_end"});
    const reply = view.text.node;
    while (view.paced.size) await frameDone();
    if (reading) {
      log.scrollTop -= 150;
      if (document.hidden) log.dispatchEvent(new Event("scroll"));
    }
    await frameDone();
    await frameDone();
    const before = reply.getBoundingClientRect().top;
    show({type:"turn_end", status:"replied"});
    await Promise.allSettled(reply.getAnimations().map(animation => {
      if (document.hidden) animation.finish();
      return animation.finished;
    }));
    await frameDone();
    if (reading) checks.reading = !view.stuck && Math.abs(reply.getBoundingClientRect().top - before) < 2;
    else {
      checks.followWasAttached = view.stuck;
      checks.followReachedBottom = fromBottom() < 2;
      checks.following = checks.followWasAttached && checks.followReachedBottom;
    }
  }
  await api("/api/trust", { cwd:folder, trusted:true });
  const { id } = await api("/api/sessions", { cwd:folder });
  await openSession(id);
  checks.sse = view.stream.readyState === EventSource.OPEN;
  await changePermissions("ask");
  checks.permissions = view.state.permission_mode === "ask" && $("permissions").dataset.mode === "ask";
  const shell = await api("/api/sessions/" + id + "/shell",
    { command:"cat sample.txt && printf 'local' > echo.txt && cat ../outside", share:false });
  checks.shell = shell.rc === 0 && shell.output === "Freehand attachmentnot in this project";
  const endpoint = "/api/workbench/terminal";
  const term = await api(endpoint, { action:"start", session:id });
  try {
    await api(endpoint, { action:"input", session:id, id:term.id, text:"printf 'term-%s\\n' live\n" });
    for (let i = 0; i < 50; i++) {
      const data = await api("/api/workbench/terminals?session=" + id + "&id=" + term.id);
      if (data.items[0]?.output.includes("term-live")) { checks.terminal = true; break; }
      await new Promise(resolve => setTimeout(resolve, 80));
    }
    try { await desktop.restartService(); }
    catch (error) { checks.busy = error.message.includes("终端") && !document.body.inert; }
  } finally {
    await api(endpoint, { action:"close", session:id, id:term.id });
  }
  const html = await api("/api/sessions/" + id + "/file-preview?path=test.html");
  const frame = document.createElement("iframe");
  frame.sandbox = "allow-scripts";
  frame.hidden = true;
  window.addEventListener("message", event => {
    if (event.source === frame.contentWindow && event.data?.preview === true) {
      checks.preview = !event.data.bridge && !event.data.auth;
      frame.remove();
    }
  });
  frame.src = html.preview_url;
  document.body.appendChild(frame);
  // Exercise the real upstream panel but never open a browser or dev service.
  await window.freehandWorkbench.open("preview");
  const address = document.querySelector(".preview-address");
  address.value = "http://localhost:1";
  address.form.requestSubmit();
  await new Promise(resolve => setTimeout(resolve, 75));
  const stage = document.querySelector(".preview-stage");
  checks.developerPreview = !!stage.querySelector("button.btn.ink") && !stage.querySelector("iframe");
  closeDrawer();
  desktop.onCommand((name, target) => {
    if (name === "session" && target === id) checks.cardClick = true;
  });
  window.__cardCheck = () => {
    desktop.attention();
    desktop.notify("Freehand integration", "Test", id, { ok:true, lang:"zh-CN" });
  };
  window.__restartCheck = async () => {
    keepDraft();
    saveDrafts();
    await freehandStorage.flush();
    await desktop.saveUIState({ "freehand.tauriSmoke": location.port });
    await desktop.restartService();
  };
})();

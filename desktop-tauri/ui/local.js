(() => {
  "use strict";
  if (window !== window.top) return;
  const send = (op, data = null) => window.__TAURI_INTERNALS__.invoke("auxiliary", { op, data }).catch(() => {});
  if (location.pathname === "/notice.html") {
    let receive, clear;
    const size = () => {
      const cards = document.querySelectorAll("#stack .slot");
      send("resize", cards.length ? Math.ceil(document.querySelector("#stack").scrollHeight) : 0);
    };
    window.freehandNotice = Object.freeze({
      onNotice: fn => { receive = fn; },
      onClear: fn => { clear = fn; },
      resize: value => value ? size() : send("resize", 0),
      open: id => send("open", String(id || "")),
      pointer: () => {}  // This window fits the card stack. No transparent overlay.
    });
    window.__card = message => message ? receive?.(message) : clear?.();
    document.addEventListener("DOMContentLoaded", () => {
      const style = document.createElement("style");
      style.textContent = "#stack{padding:0;background:var(--raised)}.card{box-shadow:none;border:0}";
      document.head.append(style);
      new ResizeObserver(size).observe(document.querySelector("#stack"));
      send("noticeReady");
    });
  } else {
    window.__status = message => {
      const error = !!message;
      document.getElementById("title").textContent = error ? "暂时无法连接 Freehand" : "Freehand";
      document.getElementById("message").textContent = message || "正在连接本地服务…";
      document.getElementById("actions").hidden = !error;
    };
    document.addEventListener("DOMContentLoaded", () => {
      document.getElementById("exit").addEventListener("click", () => send("exit"));
      document.getElementById("retry").addEventListener("click", () => {
        window.__status("");
        send("retry");
      });
      send("start");
    });
  }
})();

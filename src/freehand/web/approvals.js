// Only the active chat can answer a live request. Replayed events never grant access.
"use strict";

window.freehandApprovals = (() => {
  function render(request) {
    if (request?.kind === "review") request = null;
    const area = $("approval");
    if (!area || area.dataset.id === request?.id) return;
    area.replaceChildren();
    area.dataset.id = request?.id || "";
    area.hidden = !request;
    if (!request) return;
    const sid = view.session;
    // Codex tui/bottom_pane/approval_overlay.rs, restricted to choices this request can grant.
    const network = request.kind === "network";
    const head = el("div", "approval-head");
    const title = network ? 'Do you want to approve network access to "' + request.target + '"?'
      : "Would you like to run the following command?";
    head.append(el("b", "", title), el("span", "approval-project raw", request.project));
    area.append(head);
    const note = request.outage ? request.outage + "。已切换为「询问我」，沙箱仍开启。"
      : request.uncertain ? "缺少足够的审批信息，请你确认。" : "";
    if (note) area.append(el("div", "approval-note raw", note));
    for (const [label, value] of [["Reason", request.details], ["Permission rule", !network && request.target]]) {
      if (!value) continue;
      const line = el("div", "approval-note");
      line.append(el("span", "", label), el("span", "raw", value));
      area.append(line);
    }
    area.append(el("pre", "", "$ " + request.command));
    const buttons = el("div", "approval-actions");
    const options = [["once", network ? "Yes, just this once" : "Yes, proceed", "y"]];
    if (network || request.prefix) {
      options.push(["session", network ? "Yes, and allow this host for this conversation"
        : "Yes, and allow this command prefix for this session", "a"]);
      if (request.remember) options.push(["project", network ? "Yes, and allow this host in the future"
        : "Yes, and don't ask again for commands that start with", "p"]);
    }
    options.push(["deny", "No, continue without running it", "d"]);
    for (const [index, [choice, label, shortcut]] of options.entries()) {
      const button = el("button");
      button.type = "button";
      button.dataset.choice = choice;
      button.tabIndex = index === 0 ? 0 : -1;
      button.setAttribute("aria-keyshortcuts", shortcut + " " + (index + 1));
      const text = el("span");
      text.append(el("span", "", label));
      if (request.prefix && (choice === "session" || choice === "project")) {
        text.append(" ", el("code", "", request.prefix));
      }
      text.append(el("span", "approval-key", " (" + shortcut + ")"));
      button.append(el("span", "approval-index", (index + 1) + "."), text);
      button.onclick = async () => {
        if (sid !== view.session || area.dataset.id !== request.id) return;
        for (const b of buttons.children) b.disabled = true;
        try {
          await api("/api/sessions/" + sid + "/approval", {id: request.id, choice});
          if (area.dataset.id === request.id) render(null);
        } catch (err) {
          if (sid !== view.session || area.dataset.id !== request.id) return;
          for (const b of buttons.children) b.disabled = false;
          toast(err.message);
        }
      };
      buttons.append(button);
    }
    // Only an explicitly focused choice owns shortcuts. Never redirect typing in the composer.
    buttons.onkeydown = (event) => {
      if (composing(event) || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
      const list = Array.from(buttons.children);
      const index = list.indexOf(event.target);
      if (index < 0) return;
      const step = event.key === "ArrowUp" ? -1 : event.key === "ArrowDown" ? 1 : 0;
      const target = options.findIndex(([, , key], i) => event.key === key || event.key === String(i + 1));
      if (!step && target < 0 && !["Escape", "Enter"].includes(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      if (step) list[(index + step + list.length) % list.length].focus();
      else if (!event.repeat) {
        if (event.key === "Escape") list[list.length - 1].click();
        else list[target < 0 ? index : target].click();
      }
    };
    area.append(buttons, el("div", "approval-hint", "Press enter to confirm or esc to cancel"));
  }

  async function settings(pane) {
    const summary = el("div", "approval-settings");
    const saved = el("div", "approval-settings");
    pane.append(el("h3", "", "命令审批"), summary);
    window.freehandDecisionKey?.(pane, el, card);
    pane.append(saved);
    function draw(data) {
      const source = {plan: "ChatGPT 订阅", key: "API Key", unavailable: "无法读取登录状态"}[data.source];
      const detail = data.source === "unavailable" ? source : source + " · " + data.model;
      summary.replaceChildren(card("替我决定", detail));
      if (typeof data.network_access === "boolean") {
        const network = data.network_access ? "允许联网" : "联网受限";
        summary.append(card("Codex 项目沙箱", "项目外可读，写入受限 · " + network));
      }
      saved.replaceChildren();
      if (!data.rules.length) return;
      saved.append(el("h3", "", "已记住的项目授权"));
      for (const rule of data.rules) {
        const revoke = el("button", "btn", "撤销");
        revoke.type = "button";
        revoke.onclick = async () => {
          revoke.disabled = true;
          try {
            draw(await api("/api/approvals/revoke", {id: rule.id}));
          } catch (err) {
            revoke.disabled = false;
            toast(err.message);
          }
        };
        saved.append(card(rule.project, (rule.command ? "允许在沙箱外执行 " : "允许访问 ") + rule.target, revoke));
      }
    }
    try {
      draw(await api("/api/approvals"));
    } catch (err) {
      summary.replaceChildren(card("无法读取审批设置", err.message));
    }
  }
  function status(head, state) {
    const review = !state?.stopping && state?.approval?.kind === "review" && state.approval;
    let detail = head.querySelector(".review-details");
    if (!review) { detail?.remove(); return; }
    if (!detail) {
      detail = el("span", "review-details raw");
      detail.setAttribute("role", "status");
      head.append(detail);
    }
    if (detail.textContent !== review.details) detail.textContent = review.details;
  }
  return {render, settings, status};
})();

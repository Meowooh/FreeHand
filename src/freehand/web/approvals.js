// Only the active chat can answer a live request. Replayed events never grant access.
"use strict";

window.freehandApprovals = (() => {
  function render(request) {
    const area = $("approval");
    if (!area || area.dataset.id === request?.id) return;
    area.replaceChildren();
    area.dataset.id = request?.id || "";
    area.hidden = !request;
    if (!request) return;
    const sid = view.session;
    const head = el("div", "approval-head");
    if (request.kind === "review") {
      head.setAttribute("role", "status");
      const label = request.investigating ? "Guardian 正在只读检查" : "Guardian 正在审批";
      head.append(icon("accessShield"), el("b", "", label), el("span", "approval-project", request.project));
      area.append(head);
      return;
    }
    const titles = {network: "允许访问", command: "允许"};
    const title = titles[request.kind];
    head.append(icon("accessShield"), el("b", "", title + " " + request.target + "？"),
      el("span", "approval-project", request.project));
    area.append(head);
    const note = request.outage ? request.outage + "。已切换为「询问我」，沙箱仍开启。"
      : request.uncertain ? "缺少足够的审批信息，请你确认。" : "";
    if (note) area.append(el("div", "approval-note", note));
    if (request.details) area.append(el("div", "approval-note", request.details));
    area.append(el("pre", "", request.command));
    if (request.prefix) area.append(el("div", "approval-note",
      "记住后，匹配此前缀的命令可在沙箱外执行  " + request.prefix));
    const buttons = el("div", "approval-actions");
    const options = [["deny", "拒绝"]];
    if (request.kind === "network" || request.prefix) {
      options.push(["session", "本次会话允许"]);
      if (request.remember) options.push(["project", "此项目始终允许"]);
    }
    options.push(["once", "允许这一次"]);
    for (const [choice, label] of options) {
      const button = el("button", choice === "once" ? "btn primary" : "btn", label);
      button.type = "button";
      button.dataset.choice = choice;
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
    if (request.kind === "network") {
      area.append(el("div", "approval-note", "会话和项目授权适用于该域名和端口上的所有命令。"
        + (request.remember ? "可在设置中撤销项目授权。" : "")));
    }
    area.append(buttons);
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
  return {render, settings};
})();

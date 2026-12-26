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
    const titles = {network: "允许访问", file_read: "允许读取", file_write: "允许读写", command: "允许执行"};
    const title = titles[request.kind];
    head.append(icon("accessShield"), el("b", "", title + " " + request.target + "？"),
      el("span", "approval-project", request.project));
    area.append(head);
    const note = request.outage ? request.outage + "。已切换为「询问我」，沙箱仍开启。"
      : request.uncertain ? "缺少足够的审批信息，请你确认。" : "";
    if (note) area.append(el("div", "approval-note", note));
    area.append(el("pre", "", request.command));
    const buttons = el("div", "approval-actions");
    const options = [["deny", "拒绝"]];
    if (request.kind === "network") {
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
        saved.append(card(rule.project, "允许访问 " + rule.target, revoke));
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

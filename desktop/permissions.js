// Ask in the native process before starting the local service. No project file or saved
// session can set the launch permission, and closing the dialog never grants access.
async function selectPermissions(dialog) {
  const choice = await dialog.showMessageBox({
    type: "question", title: "Freehand", message: "这次启动使用哪种命令权限？",
    detail: "询问我和替我决定都使用项目沙箱。需要额外权限时，可由你批准或交给 Decisions API。\n\n" +
      "完全访问会关闭命令沙箱和审批，允许以你的权限联网、读写和删除项目外文件。",
    buttons: ["替我决定", "询问我", "完全访问", "退出"], defaultId: 0, cancelId: 3, noLink: true,
  });
  if (choice.response === 0) return "auto";
  if (choice.response === 1) return "ask";
  if (choice.response !== 2) return null;
  const answer = await dialog.showMessageBox({
    type: "warning", title: "Freehand", message: "确认开启完全访问？",
    detail: "所有新会话默认使用完全访问，直到本次启动结束。仅在信任项目和任务时继续。",
    buttons: ["取消", "开启完全访问"], defaultId: 0, cancelId: 0, noLink: true,
  });
  return answer.response === 1 ? "full" : null;
}

module.exports = { selectPermissions };

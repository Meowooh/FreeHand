use crate::storage::Shortcuts;
use crate::{dispatch, main_window, pick_folder, Result};
use serde_json::{json, Value};
use std::collections::HashSet;
use tauri::{
    menu::{MenuBuilder, MenuEvent, MenuItemBuilder, SubmenuBuilder},
    AppHandle,
};

const PANELS: [(&str, &str, &str); 5] = [
    ("files", "Files", "Alt+1"),
    ("git", "Git", "Alt+2"),
    ("terminal", "Terminal", "Mod+J"),
    ("tasks", "Inbox", "Alt+4"),
    ("health", "Service Health", "Alt+5"),
];
const INVALID: &str = "快捷键无效或与系统菜单冲突。";

pub fn validate(keys: &Shortcuts) -> Result<()> {
    let mut used = HashSet::new();
    for (name, value) in keys {
        if !matches!(
            name.as_str(),
            "new" | "switcher" | "settings" | "sidebar" | "panel"
        ) && !PANELS.iter().any(|(key, _, _)| name == key)
        {
            return Err(INVALID);
        }
        let mut key = value.as_str();
        for modifier in ["Mod+", "Alt+", "Shift+"] {
            key = key.strip_prefix(modifier).unwrap_or(key);
        }
        if key == value
            || key.len() != 1
            || !key
                .bytes()
                .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || b",./;`=-".contains(&c))
            || matches!(
                value.as_str(),
                "Mod+Q"
                    | "Mod+W"
                    | "Mod+R"
                    | "Mod+L"
                    | "Mod+T"
                    | "Mod+C"
                    | "Mod+V"
                    | "Mod+X"
                    | "Mod+Z"
                    | "Mod+A"
                    | "Mod+O"
                    | "Mod+F"
                    | "Mod+G"
                    | "Mod+Shift+G"
            )
            || !used.insert(value)
        {
            return Err(INVALID);
        }
    }
    Ok(())
}

pub fn install(app: &AppHandle, keys: &Shortcuts) -> tauri::Result<()> {
    let action = |name: &str, text: &str, fallback: &str| {
        let keys = keys.get(name).map(String::as_str).unwrap_or(fallback);
        MenuItemBuilder::with_id(name, text)
            .accelerator(keys.replace("Mod+", "CmdOrCtrl+"))
            .build(app)
    };
    let application = SubmenuBuilder::new(app, "Freehand")
        .about(None)
        .separator()
        .item(&action("settings", "Settings…", "Mod+,")?)
        .separator()
        .services()
        .separator()
        .hide()
        .hide_others()
        .show_all()
        .separator()
        .quit()
        .build()?;
    let file = SubmenuBuilder::new(app, "File")
        .item(&action("new", "New Session", "Mod+N")?)
        .item(&action("folder", "Open Folder…", "Mod+O")?)
        .item(&action("switcher", "Go Anywhere…", "Mod+K")?)
        .separator()
        .close_window()
        .build()?;
    let edit = SubmenuBuilder::new(app, "Edit")
        .undo()
        .redo()
        .separator()
        .cut()
        .copy()
        .paste()
        .select_all()
        .separator()
        .item(&action("findtext", "Find…", "Mod+F")?)
        .item(&action("findnext", "Find Next", "Mod+G")?)
        .item(&action("findprev", "Find Previous", "Mod+Shift+G")?)
        .build()?;
    let mut view = SubmenuBuilder::new(app, "View");
    for (key, label, default) in PANELS {
        view = view.item(&action(key, label, default)?);
    }
    let view = view
        .separator()
        .item(&action("sidebar", "Toggle Sidebar", "Mod+B")?)
        .item(&action("reload", "Reload", "Mod+R")?)
        .separator()
        .item(&action("reset", "Actual Size", "Mod+0")?)
        .item(&action("in", "Zoom In", "Mod+=")?)
        .item(&action("out", "Zoom Out", "Mod+-")?)
        .separator()
        .fullscreen()
        .build()?;
    let window = SubmenuBuilder::new(app, "Window")
        .minimize()
        .maximize()
        .build()?;
    let help = SubmenuBuilder::new(app, "Help")
        .text("recovery", "Service Health & Recovery")
        .text("updates", "Check for Updates…")
        .build()?;
    let menu = MenuBuilder::new(app)
        .items(&[&application, &file, &edit, &view, &window, &help])
        .build()?;
    app.set_menu(menu)?;
    Ok(())
}

pub fn handle(app: &AppHandle, event: MenuEvent) {
    let Some(window) = main_window(app) else {
        return;
    };
    let id = event.id().as_ref();
    let (name, value) = match id {
        "new" | "settings" | "sidebar" | "findtext" | "findnext" | "findprev" => (id, Value::Null),
        "switcher" => ("find", Value::Null),
        "folder" => match pick_folder(app) {
            Ok(Some(path)) => ("folder", json!(path)),
            _ => return,
        },
        "recovery" => ("workbench", json!("health")),
        "updates" => return dispatch(&window, "warning", json!("此版本通过个人仓库手动更新。")),
        "reload" => return dispatch(&window, "reload", Value::Null),
        "in" | "out" | "reset" => {
            crate::zoom(&window, id);
            return;
        }
        key if PANELS.iter().any(|(k, _, _)| *k == key) => ("workbench", json!(key)),
        _ => return,
    };
    dispatch(&window, "menu", json!({"name":name,"value":value}));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shortcut_policy_rejects_duplicates_and_reserved_combinations() {
        let mut keys = Shortcuts::from([("settings".to_string(), "Mod+,".to_string())]);
        assert!(validate(&keys).is_ok());
        for value in ["Mod+,", "Mod+Q", "N", "Alt+Mod+K", "Cmd+K", "Mod+;B"] {
            keys.insert("new".into(), value.into());
            assert!(validate(&keys).is_err());
        }
        keys.insert("new".into(), "Mod+Alt+Shift+M".into());
        assert!(validate(&keys).is_ok());
        keys.insert("extra".into(), "Mod+P".into());
        assert!(validate(&keys).is_err());
    }
}

use crate::{connect, dispatch, foreground, main_window, storage, Desktop, Result};
use serde_json::{json, Value};
use std::sync::atomic::Ordering;
use tauri::webview::NewWindowResponse;
use tauri::{
    ipc::CapabilityBuilder, AppHandle, LogicalSize, Manager, PhysicalPosition, WebviewUrl,
    WebviewWindow, WebviewWindowBuilder,
};
use url::Url;

const LOCAL: &str = include_str!("../ui/local.js");
const ERROR: &str = "无法打开本地窗口。";

pub fn prepare(app: &AppHandle) -> tauri::Result<()> {
    app.add_capability(
        CapabilityBuilder::new("auxiliary-ui")
            .webviews(["launch", "notice"])
            .permission("allow-auxiliary"),
    )?;
    WebviewWindowBuilder::new(app, "launch", WebviewUrl::App("index.html".into()))
        .title("Freehand")
        .inner_size(480., 300.)
        .resizable(false)
        .center()
        .initialization_script(LOCAL)
        .incognito(true)
        .on_navigation(|url| local(url) && matches!(url.path(), "/" | "/index.html"))
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()?;
    Ok(())
}

fn local(url: &Url) -> bool {
    url.scheme() == "tauri" && url.host_str() == Some("localhost") && url.query().is_none()
}

pub fn failure(app: &AppHandle, message: &str) {
    if let Some(window) = main_window(app).filter(|w| w.is_visible().unwrap_or(false)) {
        dispatch(&window, "warning", json!(message));
    } else if let Some(launch) = app.get_webview_window("launch") {
        let _ = launch.eval(format!("window.__status?.({})", json!(message)));
        let _ = launch.show();
    }
    #[cfg(feature = "smoke")]
    crate::smoke::failed(app, message);
}

pub fn notify(main: &WebviewWindow, mut note: Value) -> Result<()> {
    if main.is_focused().unwrap_or(true) {
        return Ok(());
    }
    let app = main.app_handle();
    let state = app.state::<Desktop>();
    if !storage::valid_id(note["id"].as_str().ok_or(ERROR)?) || note.to_string().len() > 8192 {
        return Err(ERROR);
    }
    if !note.is_object() {
        return Err(ERROR);
    }
    note["sound"] = json!(!cfg!(feature = "smoke"));
    let mut pending = state.notes.lock().unwrap();
    pending.queue.push(note);
    if pending.queue.len() > 3 {
        pending.queue.remove(0);
    }
    if pending.ready {
        drop(pending);
        return deliver(app);
    }
    if pending.opening {
        return Ok(());
    }
    pending.opening = true;
    drop(pending);
    let created = WebviewWindowBuilder::new(app, "notice", WebviewUrl::App("notice.html".into()))
        .title("Freehand")
        .decorations(false)
        .resizable(false)
        .always_on_top(true)
        .focused(false)
        .focusable(false)
        .accept_first_mouse(true)
        .skip_taskbar(true)
        .visible(false)
        .inner_size(352., 100.)
        .initialization_script(LOCAL)
        .incognito(true)
        .on_navigation(|url| local(url) && url.path() == "/notice.html")
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build();
    if created.is_err() {
        state.notes.lock().unwrap().opening = false;
        return Err(ERROR);
    }
    Ok(())
}

#[derive(Default)]
pub struct Notes {
    opening: bool,
    ready: bool,
    queue: Vec<Value>,
}

fn deliver(app: &AppHandle) -> Result<()> {
    let window = app.get_webview_window("notice").ok_or(ERROR)?;
    let state = app.state::<Desktop>();
    let queue = std::mem::take(&mut state.notes.lock().unwrap().queue);
    for note in queue {
        window
            .eval(format!("window.__card({note})"))
            .map_err(|_| ERROR)?;
    }
    Ok(())
}

pub fn clear(window: &WebviewWindow) {
    let state = window.app_handle().state::<Desktop>();
    state.unseen.store(0, Ordering::Relaxed);
    let _ = window.set_badge_count(None);
    state.notes.lock().unwrap().queue.clear();
    if let Some(card) = window.app_handle().get_webview_window("notice") {
        let _ = card.eval("window.__card?.(null)");
        let _ = card.hide();
    }
}

fn size_notice(window: &WebviewWindow, size: f64) -> Result<()> {
    if size <= 0. {
        return window.hide().map_err(|_| ERROR);
    }
    let monitor = main_window(window.app_handle())
        .and_then(|w| w.current_monitor().ok().flatten())
        .or_else(|| window.primary_monitor().ok().flatten())
        .ok_or(ERROR)?;
    let scale = monitor.scale_factor();
    let area = monitor.work_area();
    let x = area.position.x + area.size.width as i32 - (368.0 * scale).round() as i32;
    let y = area.position.y + (16.0 * scale).round() as i32;
    window
        .set_size(LogicalSize::new(352., size.clamp(58., 420.)))
        .map_err(|_| ERROR)?;
    window
        .set_position(PhysicalPosition::new(x, y))
        .map_err(|_| ERROR)?;
    window.show().map_err(|_| ERROR)
}

#[tauri::command]
pub async fn auxiliary(window: WebviewWindow, op: String, data: Value) -> Result<()> {
    if !local(&window.url().map_err(|_| ERROR)?) {
        return Err(ERROR);
    }
    let app = window.app_handle();
    let state = app.state::<Desktop>();
    match (window.label(), op.as_str()) {
        ("launch", "start" | "retry") => {
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                if let Err(e) = connect(&app, false) {
                    failure(&app, e);
                }
            });
        }
        ("launch", "exit") => app.exit(0),
        ("notice", "noticeReady") => {
            state.notes.lock().unwrap().ready = true;
            deliver(app)?;
        }
        ("notice", "resize") => size_notice(&window, data.as_f64().ok_or(ERROR)?)?,
        ("notice", "open") => {
            let id = data
                .as_str()
                .filter(|id| storage::valid_id(id))
                .ok_or(ERROR)?;
            if let Some(main) = main_window(app) {
                foreground(&main);
                if !id.is_empty() {
                    dispatch(&main, "menu", json!({"name":"session", "value":id}));
                }
            }
        }
        _ => return Err(ERROR),
    }
    Ok(())
}

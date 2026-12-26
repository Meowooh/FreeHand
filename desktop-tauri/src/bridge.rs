//! A single narrow compatibility surface. Dynamic Tauri capability, sender,
//! origin, route and the per-window lease are all checked on every operation.
use crate::{connect, files, foreground, menu, storage, windows, Desktop, Result, Session};
use serde_json::{json, Value};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::Ordering;
use tauri::{AppHandle, Manager, WebviewWindow};
use url::Url;

const INVALID: &str = "无效的桌面请求。";
const FOREIGN: &str = "此页面无法使用桌面操作。";
const DIALOG: &str = "无法完成窗口操作。";

fn remember(app: &AppHandle, value: Option<PathBuf>) -> Result<()> {
    if value
        .as_ref()
        .is_some_and(|p| !p.is_absolute() || !p.is_dir())
    {
        return Err("项目目录不存在。");
    }
    app.state::<Desktop>()
        .store
        .lock()
        .unwrap()
        .save(|p| p.folder = value)
}

pub fn pick_folder(app: &AppHandle) -> Result<Option<PathBuf>> {
    let folder = rfd::FileDialog::new().pick_folder();
    if folder.is_some() {
        remember(app, folder.clone())?;
    }
    Ok(folder)
}

fn remember_session(state: &Desktop, data: &Value) -> Result<()> {
    let id = string(data)?;
    if !storage::valid_id(id) {
        return Err(INVALID);
    }
    state.store.lock().unwrap().save(|p| p.session = id.into())
}

fn string(value: &Value) -> Result<&str> {
    value.as_str().ok_or(INVALID)
}

fn external(session: &Session, address: &str) -> Result<Url> {
    let url = Url::parse(address).map_err(|_| INVALID)?;
    if !matches!(url.scheme(), "https" | "http")
        || url.host_str().is_none()
        || url.password().is_some()
        || !url.username().is_empty()
        || address.len() > 16384
        || session.service.contains_secret(address)
        || address.contains(&session.lease)
        || url.origin().ascii_serialization() == session.service.origin()
        || url
            .query_pairs()
            .any(|(_, v)| session.service.contains_secret(&v))
    {
        return Err(FOREIGN);
    }
    Ok(url)
}

fn with_session<T>(
    window: &WebviewWindow,
    lease: &str,
    f: impl FnOnce(&mut Session) -> Result<T>,
) -> Result<T> {
    let state = window.app_handle().state::<Desktop>();
    let mut current = state.current.lock().unwrap();
    let session = current
        .as_mut()
        .filter(|s| s.label == window.label() && s.lease == lease)
        .ok_or(FOREIGN)?;
    f(session)
}

#[tauri::command]
pub async fn desktop(
    window: WebviewWindow,
    lease: String,
    op: String,
    data: Value,
) -> Result<Value> {
    // Waiting on the window manager, a panel or the daemon must never block
    // WebKit's main thread or the asynchronous runtime's worker pool.
    tauri::async_runtime::spawn_blocking(move || handle(&window, &lease, &op, &data))
        .await
        .map_err(|_| DIALOG)?
}

fn handle(window: &WebviewWindow, lease: &str, op: &str, data: &Value) -> Result<Value> {
    let app = window.app_handle();
    let state = app.state::<Desktop>();
    let url = window.url().map_err(|_| FOREIGN)?;
    with_session(window, lease, |s| {
        if s.service.accepts(&url) {
            Ok(())
        } else {
            Err(FOREIGN)
        }
    })?;
    match op {
        "ready" => {
            with_session(window, lease, |s| {
                if s.ready {
                    return Err(INVALID);
                }
                s.ready = true;
                Ok(())
            })?;
            state.connecting.store(false, Ordering::Release);
            if let Some(launch) = app.get_webview_window("launch") {
                let _ = launch.hide();
            }
            foreground(window);
            #[cfg(feature = "smoke")]
            crate::smoke::ready(window);
        }
        "startupFailed" => {
            state.connecting.store(false, Ordering::Release);
            windows::failure(app, "本地工作台初始化失败，请检查沙箱和本地服务。");
        }
        "decisionKeyStatus" if data.is_null() => {
            return Ok(json!(crate::decision_key::configured(&state.cli)?));
        }
        "decisionKeyEdit" if data.is_null() => {
            let saved = crate::decision_key::edit(window, &state.cli, || {
                with_session(window, lease, |_| Ok(()))
            })?;
            return Ok(json!(saved));
        }
        "pickFolder" => return Ok(json!(pick_folder(app)?)),
        "lastFolder" => return Ok(json!(state.store.lock().unwrap().preferences().folder())),
        "rememberFolder" => {
            remember(
                app,
                if data.is_null() {
                    None
                } else {
                    Some(PathBuf::from(string(data)?))
                },
            )?;
        }
        "session" => remember_session(&state, data)?,
        "setShortcuts" => {
            let keys: storage::Shortcuts =
                serde_json::from_value(data.clone()).map_err(|_| INVALID)?;
            menu::validate(&keys)?;
            if state.store.lock().unwrap().preferences().shortcuts != keys {
                menu::install(app, &keys).map_err(|_| INVALID)?;
                state.store.lock().unwrap().save(|p| p.shortcuts = keys)?;
            }
        }
        "saveAs" => return Ok(json!(files::save_as(string(data)?))),
        "pickFiles" => {
            let paths = rfd::FileDialog::new().pick_files().unwrap_or_default();
            return with_session(window, lease, |s| s.files.register(paths, false));
        }
        "read" | "thumbnail" => {
            let file = with_session(window, lease, |s| s.files.take(string(data)?))?;
            return Ok(Value::String(if op == "read" {
                file.read()?
            } else {
                file.thumbnail().unwrap_or_default()
            }));
        }
        "download" => files::download(string(&data["name"])?, string(&data["contents"])?)?,
        "saveUIState" | "ackUIState" => state
            .store
            .lock()
            .unwrap()
            .patch(data, op == "ackUIState")?,
        "restart" => {
            remember_session(&state, &data["session"])?;
            connect(app, data["stop"].as_bool().ok_or(INVALID)?)?;
            return Ok(json!({"ok":true}));
        }
        "focus" => foreground(window),
        "drag" => window.start_dragging().map_err(|_| DIALOG)?,
        "zoomWindow" => {
            if window.is_maximized().map_err(|_| DIALOG)? {
                window.unmaximize()
            } else {
                window.maximize()
            }
            .map_err(|_| DIALOG)?;
        }
        "attention" => {
            if !window.is_focused().unwrap_or(true) {
                let count = state.unseen.fetch_add(1, Ordering::Relaxed) + 1;
                let _ = window.set_badge_count(Some(count));
            }
        }
        "notify" => windows::notify(window, data.clone())?,
        "open" => {
            let url = with_session(window, lease, |s| external(s, string(data)?))?;
            if !Command::new("/usr/bin/open")
                .arg(url.as_str())
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .map_err(|_| DIALOG)?
                .success()
            {
                return Err(DIALOG);
            }
        }
        "keepOpen" => state.closing.store(false, Ordering::Release),
        "close" if state.closing.load(Ordering::Acquire) => {
            let _ = remember_session(&state, data);
            app.exit(0);
        }
        _ => return Err(INVALID),
    }
    Ok(Value::Null)
}

//! Freehand's macOS shell. Python remains the sole owner of agent sessions,
//! authentication, permission changes and command execution.
mod bridge;
mod decision_key;
mod files;
mod menu;
mod service;
#[cfg(feature = "smoke")]
mod smoke;
mod storage;
mod windows;

use bridge::pick_folder;
use serde_json::{json, Value};
use service::Service;
use std::path::PathBuf;
use std::sync::{
    atomic::{AtomicBool, AtomicI64, Ordering},
    Mutex,
};
use std::thread;
use std::time::Duration;
use storage::{Bounds, Store};
use tauri::{
    ipc::CapabilityBuilder, webview::NewWindowResponse, AppHandle, DragDropEvent, LogicalPosition,
    Manager, RunEvent, TitleBarStyle, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
};
use url::Url;
use uuid::Uuid;

type Result<T> = std::result::Result<T, &'static str>;
const WINDOW_ERROR: &str = "无法创建 Freehand 窗口。请重新启动。";

struct Session {
    label: String,
    lease: String,
    service: Service,
    files: files::Files,
    zoom: f64,
    ready: bool,
}

struct Desktop {
    home: PathBuf,
    cli: PathBuf,
    instance: String,
    store: Mutex<Store>,
    current: Mutex<Option<Session>>,
    notes: Mutex<windows::Notes>,
    connecting: AtomicBool,
    closing: AtomicBool,
    unseen: AtomicI64,
}

impl Desktop {
    fn init() -> Result<Self> {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .filter(|p| p.is_absolute() && p.is_dir())
            .ok_or("请检查本地用户目录。")?;
        let root = std::env::var_os("FREEHAND_HOME")
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
            .unwrap_or_else(|| home.join(".freehand"));
        let exe = std::env::current_exe().map_err(|_| WINDOW_ERROR)?;
        let cli = exe
            .parent()
            .and_then(|p| p.parent())
            .ok_or(WINDOW_ERROR)?
            .join("Resources/freehand/freehand");
        Ok(Self {
            home,
            cli,
            instance: format!("tauri-{}", Uuid::new_v4()),
            store: Mutex::new(Store::new(&root)?),
            current: Mutex::new(None),
            notes: Mutex::default(),
            connecting: AtomicBool::new(false),
            closing: AtomicBool::new(false),
            unseen: AtomicI64::new(0),
        })
    }

    fn active(&self) -> Option<(String, Service)> {
        self.current
            .lock()
            .unwrap()
            .as_ref()
            .map(|s| (s.label.clone(), s.service.clone()))
    }
}

fn main_window(app: &AppHandle) -> Option<WebviewWindow> {
    let (label, _) = app.try_state::<Desktop>()?.active()?;
    app.get_webview_window(&label)
}

fn foreground(window: &WebviewWindow) {
    let _ = window.unminimize();
    let _ = window.show();
    let _ = window.set_focus();
}

fn reopen(app: &AppHandle) {
    if let Some(window) = main_window(app)
        .filter(|w| w.is_visible().unwrap_or(false))
        .or_else(|| app.get_webview_window("launch"))
    {
        foreground(&window);
    }
}

fn dispatch(window: &WebviewWindow, name: &str, data: Value) {
    let _ = window.eval(format!(
        "window.__freehandDispatch?.({}, {data})",
        json!(name)
    ));
}

fn zoom(window: &WebviewWindow, action: &str) {
    let state = window.app_handle().state::<Desktop>();
    let scale = {
        let mut current = state.current.lock().unwrap();
        let Some(active) = current.as_mut() else {
            return;
        };
        active.zoom = match action {
            "in" => (active.zoom + 0.1).min(2.5),
            "out" => (active.zoom - 0.1).max(0.5),
            _ => 1.,
        };
        active.zoom
    };
    let _ = window.set_zoom(scale);
}

fn remember_bounds(window: &WebviewWindow) {
    if window.is_fullscreen().unwrap_or(true) || window.is_minimized().unwrap_or(true) {
        return;
    }
    if let (Ok(pos), Ok(size), Ok(scale)) = (
        window.outer_position(),
        window.inner_size(),
        window.scale_factor(),
    ) {
        let pos = pos.to_logical::<f64>(scale);
        let size = size.to_logical::<f64>(scale);
        let bounds = Bounds {
            left: pos.x,
            top: pos.y,
            width: size.width,
            height: size.height,
        };
        let state = window.app_handle().state::<Desktop>();
        let _ = state
            .store
            .lock()
            .unwrap()
            .save(|s| s.bounds = Some(bounds));
    }
}

fn visible_bounds(app: &AppHandle, saved: Option<Bounds>) -> Option<Bounds> {
    let mut b = saved?;
    let monitors = app.available_monitors().ok()?;
    // A removed display must not strand the title bar off screen.
    for monitor in monitors {
        let area = monitor.work_area();
        let origin = area.position.to_logical::<f64>(monitor.scale_factor());
        let size = area.size.to_logical::<f64>(monitor.scale_factor());
        if b.left >= origin.x - 4.
            && b.top >= origin.y - 4.
            && b.left + 120. <= origin.x + size.width
            && b.top + 45. <= origin.y + size.height
        {
            b.width = b.width.max(420.).min(size.width);
            b.height = b.height.max(480.).min(size.height);
            b.left = b.left.min(origin.x + size.width - b.width);
            b.top = b.top.min(origin.y + size.height - b.height);
            return Some(b);
        }
    }
    None
}

fn navigation(service: &Service, url: &Url) -> bool {
    if service.accepts(url) {
        return true;
    }
    // WKWebView reports subframe navigations here as well. Only Freehand's
    // ticketed PDFs and its isolated HTML document grants are embeddable.
    if url.scheme() != "http"
        || url.host_str() != Some("127.0.0.1")
        || url.port().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || service.contains_secret(url.as_str())
    {
        return false;
    }
    if url.origin().ascii_serialization() == service.origin() {
        return url.path().starts_with("/api/sessions/")
            && url.path().ends_with("/pdf")
            && url
                .query_pairs()
                .any(|(name, value)| name == "ticket" && !value.is_empty());
    }
    let Some((grant, name)) = url.path().trim_start_matches('/').split_once('/') else {
        return false;
    };
    let lower = name.to_ascii_lowercase();
    grant.len() == 32
        && grant
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_'))
        && (lower.ends_with(".html") || lower.ends_with(".htm"))
        && url.query().is_none()
}

fn page(app: &AppHandle, service: Service) -> Result<()> {
    let state = app.state::<Desktop>();
    let prefs = state.store.lock().unwrap().preferences();
    let label = format!("main-{}", Uuid::new_v4().simple());
    let lease = Uuid::new_v4().to_string();
    let mut url = Url::parse(&service.origin()).map_err(|_| WINDOW_ERROR)?;
    if !prefs.session.is_empty() && storage::valid_id(&prefs.session) {
        url.set_fragment(Some(&prefs.session));
    }
    app.add_capability(
        CapabilityBuilder::new(format!("bridge-{label}"))
            .local(false)
            .webview(label.clone())
            .remote(format!("{}/", service.origin()))
            .permission("allow-desktop"),
    )
    .map_err(|_| WINDOW_ERROR)?;
    let gate = service.clone();
    let mut builder = WebviewWindowBuilder::new(app, &label, WebviewUrl::External(url))
        .title("Freehand")
        .title_bar_style(TitleBarStyle::Overlay)
        .hidden_title(true)
        .traffic_light_position(LogicalPosition::new(14., 14.))
        .min_inner_size(420., 480.)
        .visible(false)
        .incognito(true)
        .initialization_script(service.initialization(&lease))
        .on_navigation(move |url| navigation(&gate, url))
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .on_download(|_, _| false);
    // A covered CI window can suspend the frame callbacks driving the streaming test.
    #[cfg(feature = "smoke")]
    {
        builder = builder
            .background_throttling(tauri::utils::config::BackgroundThrottlingPolicy::Disabled);
    }
    builder = match visible_bounds(app, prefs.bounds) {
        Some(b) => builder
            .inner_size(b.width, b.height)
            .position(b.left, b.top),
        None => builder.inner_size(1280., 860.).prevent_overflow().center(),
    };
    let old = state.current.lock().unwrap().replace(Session {
        label: label.clone(),
        lease,
        service,
        files: files::Files::default(),
        zoom: 1.,
        ready: false,
    });
    let window = match builder.build() {
        Ok(w) => w,
        Err(_) => {
            *state.current.lock().unwrap() = old;
            return Err(WINDOW_ERROR);
        }
    };
    if let Some(previous) = old.and_then(|s| app.get_webview_window(&s.label)) {
        let _ = previous.destroy();
    }
    let webview = window.clone();
    window.on_window_event(move |event| match event {
        WindowEvent::CloseRequested { api, .. } => {
            api.prevent_close();
            request_close(&webview);
        }
        WindowEvent::Focused(true) => windows::clear(&webview),
        WindowEvent::DragDrop(event) => drag(&webview, event),
        _ => {}
    });
    let app = app.clone();
    thread::spawn(move || {
        thread::sleep(Duration::from_secs(22));
        let state = app.state::<Desktop>();
        if state
            .current
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|s| s.label == label && !s.ready)
        {
            state.connecting.store(false, Ordering::Release);
            windows::failure(&app, "WebKit 未能加载本地工作台。请重试。");
        }
    });
    Ok(())
}

fn connect(app: &AppHandle, stop: bool) -> Result<()> {
    let state = app.state::<Desktop>();
    if state.connecting.swap(true, Ordering::AcqRel) {
        return Err("本地服务正在启动。");
    }
    let result = (|| {
        if let Some(current) = main_window(app) {
            remember_bounds(&current);
        }
        if stop {
            let (_, active) = state.active().ok_or(WINDOW_ERROR)?;
            active.stop()?;
        }
        let cwd = state
            .store
            .lock()
            .unwrap()
            .preferences()
            .folder()
            .unwrap_or_else(|| state.home.clone());
        let service = service::launch(&state.cli, &cwd, &state.instance)?;
        state
            .store
            .lock()
            .unwrap()
            .replay(|data| service.replay(data))?;
        page(app, service)
    })();
    if result.is_err() {
        state.connecting.store(false, Ordering::Release);
    }
    result
}

fn drag(window: &WebviewWindow, event: &DragDropEvent) {
    use objc2_app_kit::{NSEvent, NSEventModifierFlags};
    match event {
        DragDropEvent::Enter { .. } => dispatch(window, "drag", json!(true)),
        DragDropEvent::Leave => dispatch(window, "drag", json!(false)),
        DragDropEvent::Drop { paths, .. } => {
            let shift = NSEvent::modifierFlags_class().contains(NSEventModifierFlags::Shift);
            send_files(window, paths.clone(), shift);
        }
        _ => {}
    }
}

fn send_files(window: &WebviewWindow, paths: Vec<PathBuf>, shift: bool) {
    let state = window.app_handle().state::<Desktop>();
    let result = {
        let mut current = state.current.lock().unwrap();
        let Some(s) = current
            .as_mut()
            .filter(|s| s.label == window.label() && s.ready)
        else {
            return;
        };
        s.files.register(paths, shift)
    };
    match result {
        Ok(files) => dispatch(window, "drop", json!({"files":files,"pathsOnly":shift})),
        Err(message) => {
            dispatch(window, "drag", json!(false));
            dispatch(window, "warning", json!(message));
        }
    }
}

fn request_close(window: &WebviewWindow) {
    let state = window.app_handle().state::<Desktop>();
    if state.closing.swap(true, Ordering::AcqRel) {
        return;
    }
    remember_bounds(window);
    dispatch(window, "flush", Value::Null);
    // A terminated WebKit process cannot answer. Recovery entries were saved
    // as the user typed, independently of this final flush.
    let app = window.app_handle().clone();
    thread::spawn(move || {
        thread::sleep(Duration::from_secs(6));
        if app.state::<Desktop>().closing.load(Ordering::Acquire) {
            app.exit(0);
        }
    });
}

fn heartbeat(app: AppHandle) {
    let mut misses = 0;
    loop {
        thread::sleep(Duration::from_secs(if cfg!(feature = "smoke") {
            2
        } else {
            30
        }));
        let state = app.state::<Desktop>();
        if state.connecting.load(Ordering::Acquire) {
            misses = 0;
            continue;
        }
        let Some((label, service)) = state.active() else {
            continue;
        };
        if service.ping().is_ok() {
            misses = 0;
            continue;
        }
        misses += 1;
        if misses >= 2 {
            misses = 0;
            if let Some(window) = app.get_webview_window(&label) {
                dispatch(&window, "reconnect", Value::Null);
            }
        }
    }
}

fn main() {
    #[cfg(feature = "smoke")]
    smoke::isolate();
    let context: tauri::Context<tauri::Wry> = tauri::generate_context!();
    #[cfg(feature = "smoke")]
    let context = {
        let mut context = context;
        context.config_mut().identifier.push_str(".integration");
        context
    };
    let application = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| reopen(app)))
        .invoke_handler(tauri::generate_handler![
            bridge::desktop,
            windows::auxiliary
        ])
        .on_menu_event(menu::handle)
        .setup(|app| {
            let state = Desktop::init()?;
            let keys = state.store.lock().unwrap().preferences().shortcuts;
            app.manage(state);
            let handle = app.handle();
            if menu::validate(&keys).is_err() || menu::install(handle, &keys).is_err() {
                menu::install(handle, &Default::default())?;
            }
            windows::prepare(handle)?;
            let handle = handle.clone();
            thread::spawn(move || heartbeat(handle));
            #[cfg(feature = "smoke")]
            smoke::watchdog(app.handle().clone());
            Ok(())
        })
        .build(context);
    match application {
        Ok(app) => app.run(|handle, event| match event {
            RunEvent::Reopen { .. } => reopen(handle),
            RunEvent::ExitRequested {
                api, code: None, ..
            } => {
                if let Some(window) =
                    main_window(handle).filter(|w| w.is_visible().unwrap_or(false))
                {
                    api.prevent_exit();
                    request_close(&window);
                }
            }
            _ => {}
        }),
        Err(err) => {
            eprintln!("Freehand could not initialize: {err}");
            #[cfg(not(feature = "smoke"))]
            rfd::MessageDialog::new()
                .set_level(rfd::MessageLevel::Error)
                .set_title("Freehand")
                .set_description("无法启动窗口。请检查应用文件和本地数据目录。")
                .show();
            std::process::exit(1);
        }
    }
}

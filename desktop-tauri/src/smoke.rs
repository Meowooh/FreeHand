//! Compiled only into a throwaway build. This feature never ships.
use crate::{dispatch, main_window, send_files, Desktop, Result};
use serde_json::json;
use std::env;
use std::path::PathBuf;
use std::sync::{
    atomic::{AtomicUsize, Ordering},
    mpsc,
};
use std::thread;
use std::time::{Duration, Instant};
use tauri::{AppHandle, Manager, WebviewWindow};

static PAGES: AtomicUsize = AtomicUsize::new(0);

fn project() -> PathBuf {
    PathBuf::from(env::var_os("FREEHAND_TEST_PROJECT").expect("use scripts/bundle.py --smoke"))
}

pub fn isolate() {
    let dir = project();
    let parent = dir.parent().unwrap();
    assert_eq!(parent.parent().unwrap().to_str(), Some("/private/tmp"));
    assert!(!dir.is_symlink() && !parent.is_symlink());
    assert!(parent
        .file_name()
        .unwrap()
        .to_string_lossy()
        .starts_with("fh-build-"));
    assert_eq!(
        PathBuf::from(env::var_os("HOME").unwrap()),
        parent.join("home")
    );
    let private = parent.join("home/.freehand");
    assert!(!private.exists() && !private.is_symlink());
    assert_eq!(
        PathBuf::from(env::var_os("FREEHAND_HOME").unwrap()),
        private
    );
    let store = crate::storage::Store::new(&private).unwrap();
    store.save(|p| p.folder = Some(dir)).unwrap();
}

fn check(window: &WebviewWindow, expression: &str) -> bool {
    let (tx, rx) = mpsc::channel();
    let js = format!("(()=>{{try {{window.__hiddenFrame?.(); return !!({expression})}} catch {{return false}}}})()");
    if window
        .eval_with_callback(js, move |v| {
            let _ = tx.send(v == "true");
        })
        .is_err()
    {
        return false;
    }
    rx.recv_timeout(Duration::from_secs(3)).unwrap_or(false)
}

fn wait(window: &WebviewWindow, label: &'static str, test: &str) -> Result<()> {
    let end = Instant::now() + Duration::from_secs(9);
    while Instant::now() < end {
        if check(window, test) {
            println!("ok   {label}");
            return Ok(());
        }
        thread::sleep(Duration::from_millis(120));
    }
    Err(label)
}

pub fn watchdog(app: AppHandle) {
    thread::spawn(move || {
        thread::sleep(Duration::from_secs(90));
        failed(&app, "WebKit timeout");
    });
}

fn diagnostic(app: &AppHandle) {
    if let Some(page) = main_window(app).or_else(|| app.get_webview_window("launch")) {
        for (key, test) in [
            ("loaded", "document.readyState === 'complete'"),
            (
                "IPC",
                "typeof window.__TAURI_INTERNALS__?.invoke === 'function'",
            ),
            ("native", "!!window.freehandDesktop"),
            ("local", "!!window.__status"),
            ("auth", "!!window.freehandAuthHeaders"),
            ("bootstrap", "!!window.freehandSavedState"),
            ("overview", "!!view.overview"),
            ("splashGone", "!document.getElementById('splash')"),
            ("visible", "document.visibilityState === 'visible'"),
            ("pacingDone", "view.paced.size === 0"),
            ("waitingFrame", "typeof window.__hiddenFrame === 'function'"),
            ("pendingPacer", "!!pacer"),
            ("followingVisible", "window.__checks?.startedVisible"),
            (
                "followMeasured",
                "typeof window.__checks?.following === 'boolean'",
            ),
            ("followWasAttached", "window.__checks?.followWasAttached"),
            (
                "followReachedBottom",
                "window.__checks?.followReachedBottom",
            ),
            (
                "readingMeasured",
                "typeof window.__checks?.reading === 'boolean'",
            ),
        ] {
            eprintln!("WebKit {key} = {}", check(&page, test));
        }
    }
}

pub fn failed(app: &AppHandle, message: &str) {
    eprintln!("FAILED {message}");
    let app = app.clone();
    thread::spawn(move || {
        diagnostic(&app);
        cleanup(&app);
        app.exit(1);
    });
}

fn cleanup(app: &AppHandle) {
    if let Some((_, service)) = app.state::<Desktop>().active() {
        let _ = service.stop();
    }
}

pub fn ready(page: &WebviewWindow) {
    let page = page.clone();
    thread::spawn(move || {
        let page_number = PAGES.fetch_add(1, Ordering::SeqCst);
        let result = match page_number {
            0 => initial(&page),
            1 => recovered(&page),
            2 => offline_recovery(&page),
            _ => Err("unexpected reload"),
        };
        if let Err(message) = result {
            failed(page.app_handle(), message);
        }
    });
}

fn initial(page: &WebviewWindow) -> Result<()> {
    wait(
        page,
        "WKWebView workbench",
        "view.overview && !document.getElementById('splash') && document.getElementById('input')",
    )?;
    wait(
        page,
        "bridge before upstream initialization",
        "desktop === window.freehandDesktop && desktop.platform==='darwin' && \
         document.documentElement.classList.contains('mac')",
    )?;
    wait(
        page,
        "private authentication and UI bootstrap",
        "!location.search && !sessionStorage.freehandAuthToken && \
         !localStorage.freehandAuthToken && !!freehandSavedState",
    )?;
    wait(
        page,
        "composer permissions",
        "document.getElementById('permissions').dataset.mode==='auto'",
    )?;
    dispatch(page, "menu", json!({"name":"settings"}));
    wait(
        page,
        "menu opens settings",
        "document.querySelector('dialog.settings[open] .settings-close')",
    )?;
    page.eval("document.querySelector('dialog.settings nav button[data-tab=defaults]').click()")
        .map_err(|_| "open General")?;
    wait(
        page,
        "Guardian API key missing status and native add action",
        "document.querySelector('[data-decision-key=missing] button')?.textContent.includes('添加密钥') && \
         !document.querySelector('[data-decision-key] input')",
    )?;
    page.eval("document.querySelector('[data-decision-key] button').click()")
        .map_err(|_| "add decision key")?;
    wait(
        page,
        "Guardian API key configured with a private native field",
        "document.querySelector('[data-decision-key=configured] button')?.textContent.includes('更换密钥') && \
         document.querySelector('[data-decision-key] .has')?.textContent === '已配置'",
    )?;
    page.eval(
        "document.querySelector('[data-decision-key] .what span').textContent=''; \
               document.querySelector('[data-decision-key] button').click()",
    )
    .map_err(|_| "replace decision key")?;
    wait(
        page,
        "Guardian API key replacement without exposing the input",
        "document.querySelector('[data-decision-key=configured] .what span')?.textContent.includes('密钥已保存') && \
         !document.body.textContent.includes('local test fixture')",
    )?;
    page.eval("document.querySelector('.settings-close').click()")
        .map_err(|_| "dismiss settings")?;
    wait(
        page,
        "settings closed",
        "!document.querySelector('dialog[open]')",
    )?;
    page.eval(include_str!("../ui/smoke.js"))
        .map_err(|_| "test script")?;
    for (name, expr) in [
        (
            "native folder and unauthorized IPC rejection",
            "window.__checks?.ipc",
        ),
        (
            "follow the latest reply to its end",
            "window.__checks?.following",
        ),
        (
            "keep the reader in place when work folds",
            "window.__checks?.reading",
        ),
        ("session and authenticated SSE", "window.__checks?.sse"),
        ("session permission switch", "window.__checks?.permissions"),
        (
            "sandboxed shell, workspace write and parent read",
            "window.__checks?.shell",
        ),
        ("bundled interactive PTY", "window.__checks?.terminal"),
        (
            "restart refused during terminal activity",
            "window.__checks?.busy",
        ),
        (
            "sandboxed HTML preview has no bridge or credentials",
            "window.__checks?.preview",
        ),
        (
            "development preview requires a browser action",
            "window.__checks?.developerPreview",
        ),
    ] {
        wait(page, name, expr)?;
    }
    page.hide().map_err(|_| "hide window")?;
    thread::sleep(Duration::from_millis(200));
    page.eval("window.__cardCheck()")
        .map_err(|_| "send notice")?;
    let deadline = Instant::now() + Duration::from_secs(5);
    let app = page.app_handle();
    let card = loop {
        if let Some(w) = app.get_webview_window("notice") {
            break w;
        }
        if Instant::now() > deadline {
            return Err("native notice did not open");
        }
        thread::sleep(Duration::from_millis(70));
    };
    wait(
        &card,
        "notification in a separate window",
        "document.querySelector('.card') && !window.freehandDesktop && !window.freehandAuthHeaders",
    )?;
    card.eval("document.querySelector('.card').click()")
        .map_err(|_| "click notification")?;
    wait(
        page,
        "notification returns to session",
        "window.__checks?.cardClick",
    )?;
    send_files(page, vec![project().join("sample.txt")], false);
    wait(
        page,
        "selected text attachment",
        "view.files.some(f=>f.name==='sample.txt' && f.text==='Freehand attachment')",
    )?;
    send_files(page, vec![project().join("附件.png")], false);
    wait(
        page,
        "image attachment with a Unicode filename",
        "view.images.some(f=>f.name==='附件.png' && f.mime==='image/png' && f.data.startsWith('iVBOR'))",
    )?;
    send_files(page, vec![project().join("path only.go")], true);
    wait(
        page,
        "Shift-drop is path only",
        "input.value.includes('path only.go') && !view.files.some(f=>f.name==='path only.go')",
    )?;
    page.eval("window.__restartCheck()")
        .map_err(|_| "request restart")?;
    Ok(())
}

fn recovered(page: &WebviewWindow) -> Result<()> {
    wait(
        page,
        "reopened same chat and SSE after restart",
        "view.session && location.hash==='#'+view.session && view.stream?.readyState===1",
    )?;
    wait(
        page,
        "new port and recovery replay",
        "freehandSavedState['freehand.tauriSmoke'] && freehandSavedState['freehand.tauriSmoke']!==location.port",
    )?;
    wait(
        page,
        "restored draft with attachments",
        "input.value.includes('path only.go') && view.files.length>=1 && view.images[0]?.name==='附件.png'",
    )?;
    wait(
        page,
        "fresh permission default",
        "view.state.permission_mode==='auto'",
    )?;
    // Stop the backend independently of the window. The normal heartbeat
    // must detect this and bring the unsynced draft to a fresh service.
    let (_, service) = page
        .app_handle()
        .state::<Desktop>()
        .active()
        .ok_or("no current page")?;
    service.stop()?;
    page.eval("input.value = '离线草稿 · WebKit'; keepDraft(); saveDrafts();")
        .map_err(|_| "offline edit")?;
    Ok(())
}

fn offline_recovery(page: &WebviewWindow) -> Result<()> {
    wait(
        page,
        "heartbeat reconnect and offline draft",
        "view.stream?.readyState===1 && input.value === '离线草稿 · WebKit'",
    )?;
    wait(
        page,
        "no secondary menu or startup prompt",
        "!document.querySelector('dialog[open]')",
    )?;
    let app = page.app_handle();
    cleanup(app);
    let marker = app.state::<Desktop>().home.join("smoke-passed");
    std::fs::write(marker, b"ok").map_err(|_| "smoke marker")?;
    println!("PASS WebKit smoke");
    crate::request_close(page);
    Ok(())
}

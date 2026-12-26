//! The renderer only requests a status or a native edit. Key bytes stay out of
//! WebKit, IPC payloads, HTTP, process arguments and the desktop's saved state.
use crate::Result;
use objc2::{MainThreadMarker, MainThreadOnly};
use objc2_app_kit::{NSAlert, NSSecureTextField};
use objc2_foundation::{ns_string, NSPoint, NSRect, NSSize};
use std::path::Path;
use std::sync::{mpsc, Mutex};
use tauri::WebviewWindow;

const UNAVAILABLE: &str = "无法访问钥匙串，请解锁后重试。";
const INVALID: &str = "请输入完整的 OpenAI API Key，密钥应以 sk- 开头。";
const DIALOG: &str = "无法打开密钥输入框，请重试。";
static EDIT: Mutex<()> = Mutex::new(());

struct Secret(Vec<u8>);
impl Drop for Secret {
    fn drop(&mut self) {
        self.0.fill(0);
    }
}

#[cfg(not(feature = "smoke"))]
fn helper(cli: &Path, operation: &str, key: Option<&Secret>) -> Result<i32> {
    use std::io::Write;
    use std::process::{Command, Stdio};

    let mut command = Command::new(cli);
    command
        .args(["__decision_key__", operation])
        .env_clear()
        .env("HOME", std::env::var_os("HOME").ok_or(UNAVAILABLE)?)
        .env("LANG", "en_US.UTF-8")
        .env("PATH", "/usr/bin:/bin")
        .stdin(if key.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let mut child = command.spawn().map_err(|_| UNAVAILABLE)?;
    if let Some(secret) = key {
        let sent = child
            .stdin
            .take()
            .is_some_and(|mut pipe| pipe.write_all(&secret.0).is_ok());
        if !sent {
            let _ = child.wait();
            return Err(UNAVAILABLE);
        }
    }
    child.wait().ok().and_then(|s| s.code()).ok_or(UNAVAILABLE)
}

#[cfg(feature = "smoke")]
fn helper(_: &Path, operation: &str, key: Option<&Secret>) -> Result<i32> {
    // An isolated HOME does not isolate the login keychain. Never touch it in smoke builds.
    use std::sync::atomic::{AtomicU8, Ordering};
    static SAVED: AtomicU8 = AtomicU8::new(0);
    if operation == "status" {
        return Ok(if SAVED.load(Ordering::SeqCst) == 0 {
            44
        } else {
            0
        });
    }
    if key.is_none_or(|k| k.0 != b"local test fixture") {
        return Err(INVALID);
    }
    if matches!(
        (SAVED.fetch_add(1, Ordering::SeqCst), operation),
        (0, "add") | (1, "replace")
    ) {
        Ok(0)
    } else {
        Err(UNAVAILABLE)
    }
}

pub fn configured(cli: &Path) -> Result<bool> {
    match helper(cli, "status", None)? {
        0 => Ok(true),
        44 => Ok(false),
        _ => Err(UNAVAILABLE),
    }
}

fn prompt(replace: bool) -> Result<Option<Secret>> {
    let mtm = MainThreadMarker::new().ok_or(DIALOG)?;
    let alert = NSAlert::new(mtm);
    alert.setMessageText(if replace {
        ns_string!("更换 Decision API Key")
    } else {
        ns_string!("添加 Decision API Key")
    });
    alert.setInformativeText(ns_string!(
        "请输入 OpenAI API Key。密钥保存在 Mac 钥匙串中，仅用于「替我决定」。"
    ));
    alert.addButtonWithTitle(if replace {
        ns_string!("替换")
    } else {
        ns_string!("保存")
    });
    alert
        .addButtonWithTitle(ns_string!("取消"))
        .setKeyEquivalent(ns_string!("\x1b"));
    let field = NSSecureTextField::initWithFrame(
        NSSecureTextField::alloc(mtm),
        NSRect::new(NSPoint::new(0., 0.), NSSize::new(320., 24.)),
    );
    field.setPlaceholderString(Some(ns_string!("sk-…")));
    field.setUsesSingleLineMode(true);
    field.setEditable(true);
    field.setSelectable(true);
    alert.setAccessoryView(Some(&field));
    alert.window().setInitialFirstResponder(Some(&field));
    #[cfg(not(feature = "smoke"))]
    let save = alert.runModal() == objc2_app_kit::NSAlertFirstButtonReturn;
    #[cfg(feature = "smoke")]
    let save = {
        field.setStringValue(ns_string!("local test fixture"));
        true
    };
    let value = save.then(|| Secret(field.stringValue().to_string().into_bytes()));
    field.setStringValue(ns_string!(""));
    Ok(value)
}

pub fn edit(
    window: &WebviewWindow,
    cli: &Path,
    still_current: impl FnOnce() -> Result<()>,
) -> Result<bool> {
    let _exclusive = EDIT.try_lock().map_err(|_| "请先完成当前密钥设置。")?;
    let replace = configured(cli)?;
    let (sender, receiver) = mpsc::sync_channel(1);
    window
        .run_on_main_thread(move || {
            let _ = sender.send(prompt(replace));
        })
        .map_err(|_| DIALOG)?;
    let Some(secret) = receiver.recv().map_err(|_| DIALOG)?? else {
        return Ok(false);
    };
    still_current()?;
    if secret.0.is_empty() || secret.0.len() > 512 {
        return Err(INVALID);
    }
    match helper(cli, if replace { "replace" } else { "add" }, Some(&secret))? {
        0 => Ok(true),
        2 => Err(INVALID),
        3 => Err("钥匙串状态已变化，请重新操作。"),
        _ => Err("无法确认密钥已保存，请检查钥匙串后重试。"),
    }
}

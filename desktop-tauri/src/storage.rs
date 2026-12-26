//! Desktop-only preferences and the write-ahead copy of unsynced drafts.
//! The canonical state stays in Freehand's authenticated workbench API.
use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::{ErrorKind, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

pub type Shortcuts = BTreeMap<String, String>;
const PREFS: &str = "window.json";
const DRAFTS: &str = "draft-recovery.json";
const INVALID: &str = "无法读取桌面状态。原始文件已保留。";
const IO: &str = "无法保存桌面状态，请检查磁盘空间和文件权限。";
const BAD_KEY: &str = "无效的界面设置。";
const LIMIT: usize = 96_000_000;
const REQUEST: usize = 64_000_000;

#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct Preferences {
    pub folder: Option<PathBuf>,
    pub session: String,
    pub bounds: Option<Bounds>,
    pub shortcuts: Shortcuts,
}

#[derive(Clone, Copy, Serialize, Deserialize)]
pub struct Bounds {
    pub left: f64,
    pub top: f64,
    pub width: f64,
    pub height: f64,
}

impl Preferences {
    pub fn folder(&self) -> Option<PathBuf> {
        self.folder
            .clone()
            .filter(|p| p.is_absolute() && p.is_dir())
    }
}

pub fn valid_id(id: &str) -> bool {
    id.len() <= 255
        && id
            .bytes()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, b'.' | b'-' | b'_'))
}

pub struct Store {
    directory: PathBuf,
}

impl Store {
    pub fn new(root: &Path) -> Result<Self> {
        let directory = root.join("desktop-tauri");
        fs::DirBuilder::new()
            .mode(0o700)
            .recursive(true)
            .create(&directory)
            .map_err(|_| IO)?;
        if directory.is_symlink() {
            return Err(IO);
        }
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o700)).map_err(|_| IO)?;
        Ok(Self { directory })
    }

    fn read<T: serde::de::DeserializeOwned + Default>(&self, leaf: &str) -> Result<T> {
        let path = self.directory.join(leaf);
        match OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)
        {
            Ok(file) => {
                let info = file.metadata().map_err(|_| INVALID)?;
                if !info.is_file() || info.len() > LIMIT as u64 {
                    return Err(INVALID);
                }
                serde_json::from_reader(file).map_err(|_| INVALID)
            }
            Err(e) if e.kind() == ErrorKind::NotFound => Ok(T::default()),
            _ => Err(INVALID),
        }
    }

    fn write(&self, leaf: &str, data: &impl Serialize) -> Result<()> {
        let encoded = serde_json::to_vec(data).map_err(|_| IO)?;
        if encoded.len() > LIMIT {
            return Err("草稿备份超过 96 MB，无法保存更多附件。");
        }
        let mut file = tempfile::NamedTempFile::new_in(&self.directory).map_err(|_| IO)?;
        file.write_all(&encoded).map_err(|_| IO)?;
        file.as_file().sync_all().map_err(|_| IO)?;
        file.persist(self.directory.join(leaf)).map_err(|_| IO)?;
        Ok(())
    }

    pub fn preferences(&self) -> Preferences {
        self.read(PREFS).unwrap_or_default()
    }

    pub fn save(&self, change: impl FnOnce(&mut Preferences)) -> Result<()> {
        let mut prefs = self.preferences();
        change(&mut prefs);
        self.write(PREFS, &prefs)
    }

    pub fn patch(&self, changes: &Value, ack: bool) -> Result<()> {
        let mut current: Map<String, Value> = self.read(DRAFTS)?;
        for (key, value) in changes.as_object().ok_or(BAD_KEY)? {
            if key.chars().count() > 200
                || !(key.starts_with("freehand.")
                    || matches!(key.as_str(), "folded" | "next" | "noside"))
            {
                return Err(BAD_KEY);
            }
            if ack {
                // An ACK for an older draft must never erase a newer edit.
                if let (Some(new), Some(old)) = (
                    value.as_object(),
                    current.get_mut(key).and_then(Value::as_object_mut),
                ) {
                    old.retain(|part, v| new.get(part) != Some(v));
                    if old.is_empty() {
                        current.remove(key);
                    }
                } else if current.get(key) == Some(value) {
                    current.remove(key);
                }
            } else if let (Some(new), Some(old)) = (
                value.as_object(),
                current.get_mut(key).and_then(Value::as_object_mut),
            ) {
                old.extend(new.clone());
            } else {
                current.insert(key.clone(), value.clone());
            }
        }
        self.write(DRAFTS, &current)
    }

    pub fn replay(&self, mut send: impl FnMut(&Value) -> Result<()>) -> Result<()> {
        let pending: Map<String, Value> = self.read(DRAFTS)?;
        // Workbench accepts up to 64 MB per request. Send independent keys
        // separately, and split a collection on draft boundaries if needed.
        for (key, value) in pending {
            let changes = json!({&key: &value});
            if encoded_size(&changes)? + 16 <= REQUEST {
                self.deliver(changes, &mut send)?;
            } else if let Some(parts) = value.as_object() {
                for (name, part) in parts {
                    self.deliver(json!({&key: {name: part}}), &mut send)?;
                }
            } else {
                return Err("单个草稿超过 64 MB，已保留备份。");
            }
        }
        Ok(())
    }

    fn deliver(&self, changes: Value, send: &mut impl FnMut(&Value) -> Result<()>) -> Result<()> {
        let body = json!({"changes": changes});
        if encoded_size(&body)? > REQUEST {
            return Err("单个草稿超过 64 MB，已保留备份。");
        }
        send(&body)?;
        self.patch(&body["changes"], true)
    }
}

fn encoded_size(value: &Value) -> Result<usize> {
    Ok(serde_json::to_vec(value).map_err(|_| INVALID)?.len())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn partial_ack_and_replay_keep_unsent_edits_and_tombstones() {
        let root = tempfile::tempdir().unwrap();
        let store = Store::new(root.path()).unwrap();
        let start = json!({"freehand.drafts":{"a":"old","b":"saved"},"noside":"yes"});
        store.patch(&start, false).unwrap();
        let edit = json!({"freehand.drafts":{"a":"new","c":null}});
        store.patch(&edit, false).unwrap();
        store.patch(&start, true).unwrap();
        assert!(store.replay(|_| Err("offline")).is_err());
        let mode = fs::metadata(store.directory.join(DRAFTS))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o600);
        let mut sent = 0;
        store
            .replay(|data| {
                assert_eq!(data["changes"], edit);
                sent += 1;
                Ok(())
            })
            .unwrap();
        assert_eq!(sent, 1);
        store.replay(|_| panic!("already acknowledged")).unwrap();
        assert!(store.patch(&json!({"auth": true}), false).is_err());
    }

    #[test]
    fn corrupt_recovery_and_symlinks_are_never_overwritten() {
        let root = tempfile::tempdir().unwrap();
        let store = Store::new(root.path()).unwrap();
        let target = store.directory.join(DRAFTS);
        fs::write(&target, b"{").unwrap();
        assert!(store.patch(&json!({"next":"a"}), false).is_err());
        assert_eq!(fs::read(&target).unwrap(), b"{");
        std::os::unix::fs::symlink(&target, store.directory.join(PREFS)).unwrap();
        assert!(store.read::<Preferences>(PREFS).is_err());
    }
}

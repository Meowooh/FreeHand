//! Native selection is the capability. Page code can only redeem a short-lived
//! handle, never submit a path for the shell to read or write.
use crate::Result;
use base64::{engine::general_purpose::STANDARD, Engine};
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};
use uuid::Uuid;

const INVALID: &str = "文件已更改或选择已过期，请重新选择。";
const READ: &str = "无法读取所选文件。";
const LIMIT: u64 = 20_000_000;
const MAX_DOWNLOAD: usize = 64_000_000;
const MAX_SELECTION: usize = 128;

struct Selection {
    handle: String,
    path: PathBuf,
    stat: fs::Metadata,
    selected: Instant,
}

#[derive(Default)]
pub struct Files(VecDeque<Selection>);

impl Files {
    pub fn register(&mut self, paths: Vec<PathBuf>, paths_only: bool) -> Result<Value> {
        if paths.len() > MAX_SELECTION {
            return Err("每次最多选择 128 个文件。");
        }
        let mut entries = Vec::new();
        for path in paths {
            if !path.is_absolute() || path.to_str().is_none() {
                return Err(INVALID);
            }
            let stat = path.symlink_metadata().map_err(|_| READ)?;
            let filename = path.file_name().and_then(|s| s.to_str()).ok_or(INVALID)?;
            let raw = paths_only || !stat.is_file();
            let mime = if raw {
                String::new()
            } else {
                mime_guess::from_path(&path)
                    .first_or_octet_stream()
                    .to_string()
            };
            let handle = Uuid::new_v4().to_string();
            entries.push(json!({
                "id":handle, "path":path, "name":filename, "size":stat.len(), "type":mime, "raw":raw
            }));
            if !raw {
                if self.0.len() == MAX_SELECTION {
                    self.0.pop_front();
                }
                self.0.push_back(Selection {
                    handle,
                    path,
                    stat,
                    selected: Instant::now(),
                });
            }
        }
        Ok(Value::Array(entries))
    }

    pub fn take(&mut self, id: &str) -> Result<SelectedFile> {
        let index = self.0.iter().position(|s| s.handle == id).ok_or(INVALID)?;
        let selected = self.0.remove(index).ok_or(INVALID)?;
        if selected.selected.elapsed() > Duration::from_secs(300) {
            return Err(INVALID);
        }
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&selected.path)
            .map_err(|_| INVALID)?;
        let now = file.metadata().map_err(|_| INVALID)?;
        let before = selected.stat;
        if !now.is_file()
            || now.dev() != before.dev()
            || now.ino() != before.ino()
            || now.len() != before.len()
            || now.mtime() != before.mtime()
            || now.mtime_nsec() != before.mtime_nsec()
        {
            return Err(INVALID);
        }
        Ok(SelectedFile {
            file,
            path: selected.path,
            size: now.len(),
        })
    }
}

pub struct SelectedFile {
    file: File,
    path: PathBuf,
    size: u64,
}

impl SelectedFile {
    pub fn read(self) -> Result<String> {
        if self.size > LIMIT {
            return Err("文件过大。");
        }
        let mut bytes = vec![];
        self.file
            .take(self.size + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| READ)?;
        if bytes.len() as u64 != self.size {
            return Err(INVALID);
        }
        Ok(STANDARD.encode(bytes))
    }

    pub fn thumbnail(self) -> Option<String> {
        let ext = self.path.extension()?.to_str()?.to_ascii_lowercase();
        if !matches!(
            ext.as_str(),
            "pdf"
                | "xls"
                | "xlsx"
                | "ods"
                | "doc"
                | "docx"
                | "odt"
                | "ppt"
                | "pptx"
                | "odp"
                | "pages"
                | "numbers"
                | "key"
        ) || self.size > 64_000_000
        {
            return None;
        }
        // Pass Quick Look an immutable snapshot, not a possibly replaced path.
        let dir = tempfile::tempdir().ok()?;
        let source = dir.path().join(format!("document.{ext}"));
        let mut copy = File::create(&source).ok()?;
        if std::io::copy(&mut self.file.take(self.size + 1), &mut copy).ok()? != self.size {
            return None;
        }
        drop(copy);
        let mut process = Command::new("/usr/bin/qlmanage")
            .args(["-t", "-s", "320", "-o"])
            .arg(dir.path())
            .arg(&source)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let until = Instant::now() + Duration::from_secs(7);
        while process.try_wait().ok()?.is_none() {
            if Instant::now() > until {
                let _ = process.kill();
                let _ = process.wait();
                return None;
            }
            thread::sleep(Duration::from_millis(60));
        }
        let output = source.with_extension(format!("{ext}.png"));
        if output.metadata().ok()?.len() > 1_000_000 {
            return None;
        }
        let image = fs::read(output).ok()?;
        if !image.starts_with(b"\x89PNG\r\n\x1a\n") {
            return None;
        }
        Some(format!("data:image/png;base64,{}", STANDARD.encode(image)))
    }
}

pub fn save_as(name: &str) -> Option<PathBuf> {
    let label = Path::new(name)
        .file_name()
        .and_then(|f| f.to_str())
        .filter(|s| s.len() <= 255 && !s.chars().any(char::is_control))
        .unwrap_or("artifact");
    rfd::FileDialog::new().set_file_name(label).save_file()
}

pub fn download(name: &str, contents: &str) -> Result<()> {
    save_download(contents, || save_as(name))
}

fn save_download(contents: &str, choose: impl FnOnce() -> Option<PathBuf>) -> Result<()> {
    if contents.len() > MAX_DOWNLOAD.div_ceil(3) * 4 {
        return Err("下载超过 64 MB。");
    }
    let bytes = STANDARD.decode(contents).map_err(|_| INVALID)?;
    if bytes.len() > MAX_DOWNLOAD {
        return Err("下载超过 64 MB。");
    }
    if let Some(path) = choose() {
        let error = "保存失败，现有文件未更改。";
        let mut tmp =
            tempfile::NamedTempFile::new_in(path.parent().ok_or(error)?).map_err(|_| error)?;
        tmp.write_all(&bytes).map_err(|_| error)?;
        tmp.as_file().sync_all().map_err(|_| error)?;
        // The system save dialog owns overwrite confirmation. Atomic rename
        // replaces that entry without following a symlink in its place.
        tmp.persist(path).map_err(|_| error)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cancelled_or_malformed_downloads_leave_files_intact() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("草稿.json");
        fs::write(&path, "old").unwrap();
        let data = STANDARD.encode("新草稿");
        assert!(save_download("!", || panic!("invalid data reached the picker")).is_err());
        save_download(&data, || None).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), "old");
        save_download(&data, || Some(path.clone())).unwrap();
        assert_eq!(fs::read_to_string(path).unwrap(), "新草稿");
    }

    #[test]
    fn saving_replaces_a_symlink_without_touching_its_target() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("private");
        let path = dir.path().join("export");
        fs::write(&target, "protected").unwrap();
        std::os::unix::fs::symlink(&target, &path).unwrap();
        save_download(&STANDARD.encode("export"), || Some(path.clone())).unwrap();
        assert_eq!(fs::read_to_string(target).unwrap(), "protected");
        assert!(!path.is_symlink());
        assert_eq!(fs::read_to_string(path).unwrap(), "export");
    }

    #[test]
    fn selected_files_are_scoped_to_one_use_and_identity() {
        let temp = tempfile::tempdir().unwrap();
        let file = temp.path().join("测试 a.go");
        fs::write(&file, "source").unwrap();
        let mut files = Files::default();
        let register = |f: &mut Files, raw| {
            f.register(vec![file.clone()], raw).unwrap()[0]["id"]
                .as_str()
                .unwrap()
                .to_string()
        };
        let first = register(&mut files, false);
        assert!(files.take(file.to_str().unwrap()).is_err());
        assert_eq!(
            files.take(&first).unwrap().read().unwrap(),
            STANDARD.encode("source")
        );
        assert!(files.take(&first).is_err());
        let raw = register(&mut files, true);
        assert!(files.take(&raw).is_err());
        let old = register(&mut files, false);
        fs::rename(&file, temp.path().join("original")).unwrap();
        fs::write(&file, "secret").unwrap();
        assert!(files.take(&old).is_err());
        let replaced = register(&mut files, false);
        fs::rename(&file, temp.path().join("new")).unwrap();
        std::os::unix::fs::symlink(temp.path().join("original"), &file).unwrap();
        assert!(files.take(&replaced).is_err());
        let link = register(&mut files, false);
        assert!(files.take(&link).is_err());
    }
}

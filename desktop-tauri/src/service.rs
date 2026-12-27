//! The signed bundle is the only source of the CLI. Never log its output,
//! forward credentials to a proxy, or follow a redirect during recovery.
use crate::Result;
use hmac::{Hmac, KeyInit, Mac};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::Sha256;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::path::Path;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};
use uuid::Uuid;

const INVALID: &str = "后台返回的地址无效，已拒绝连接。";
const UNAVAILABLE: &str = "本地服务没有响应。请稍后重试。";
const FOREIGN: &str = "无法验证本地服务的身份，未发送登录凭据。";
const BUSY: &str = "后台仍有任务或终端在运行。请完成后再重试。";
const START: &str = "本地服务未启动。请检查沙箱依赖和 Freehand 数据目录中的 web.guard.log。";
const TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Deserialize)]
struct Announcement {
    url: String,
    stale: bool,
}

#[derive(Clone)]
pub struct Service {
    port: u16,
    token: String,
}

pub fn launch(bin: &Path, cwd: &Path, instance: &str) -> Result<Service> {
    if !bin.is_file() {
        return Err("找不到应用内的 Freehand CLI。请检查应用是否完整。");
    }
    let sandbox = bin.with_file_name("sandbox/freehand-codex-sandbox");
    if !sandbox.is_file() {
        return Err("找不到应用内的 Codex 沙箱。请检查应用是否完整。");
    }
    let mut child = Command::new(bin)
        .args(["web", "--background"])
        .current_dir(cwd)
        .env("FREEHAND_GUARD_INSTANCE", instance)
        .env_remove("NODE_OPTIONS")
        .env_remove("NODE_PATH")
        .env_remove("PYTHONPATH")
        .env_remove("PYTHONHOME")
        .env_remove("FREEHAND_BIN")
        .env_remove("FREEHAND_DECISIONS_API_KEY")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|_| START)?;
    let deadline = Instant::now() + Duration::from_secs(65);
    while child.try_wait().map_err(|_| START)?.is_none() {
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err(UNAVAILABLE);
        }
        thread::sleep(Duration::from_millis(80));
    }
    let output = child.wait_with_output().map_err(|_| START)?;
    if !output.status.success() {
        let error = String::from_utf8_lossy(&output.stderr);
        return Err(if error.contains("后台仍在运行") {
            BUSY
        } else if error.contains("身份验证") {
            FOREIGN
        } else {
            START
        });
    }
    let service = Service::parse(&output.stdout)?;
    service.ping()?;
    Ok(service)
}

impl Service {
    fn parse(output: &[u8]) -> Result<Self> {
        let announcement: Announcement = serde_json::from_slice(output).map_err(|_| INVALID)?;
        if announcement.stale {
            return Err(BUSY);
        }
        let (port, token) = announcement
            .url
            .strip_prefix("http://127.0.0.1:")
            .and_then(|url| url.split_once("/?token="))
            .ok_or(INVALID)?;
        let number: u16 = port.parse().map_err(|_| INVALID)?;
        if number == 0
            || port != number.to_string()
            || token.len() != 32
            || !token
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
        {
            return Err(INVALID);
        }
        Ok(Self {
            port: number,
            token: token.into(),
        })
    }

    pub fn origin(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    pub fn accepts(&self, url: &url::Url) -> bool {
        url.origin().ascii_serialization() == self.origin()
            && url.username().is_empty()
            && url.password().is_none()
            && url.path() == "/"
            && url.query().is_none()
    }

    pub fn contains_secret(&self, value: &str) -> bool {
        value.contains(&self.token)
    }

    fn challenge(&self) -> (String, String) {
        let nonce = Uuid::new_v4().simple().to_string();
        let mut mac = Hmac::<Sha256>::new_from_slice(self.token.as_bytes()).expect("HMAC key");
        mac.update(nonce.as_bytes());
        let proof = mac.finalize().into_bytes();
        use std::fmt::Write as _;
        let mut hex = String::with_capacity(64);
        for byte in proof {
            write!(hex, "{byte:02x}").expect("write to String");
        }
        (nonce, hex)
    }

    pub fn initialization(&self, lease: &str) -> String {
        let (challenge, proof) = self.challenge();
        let config = json!({"origin": self.origin(), "token": self.token, "challenge": challenge,
                            "proof": proof, "lease": lease});
        format!("({})({config})", include_str!("../ui/bridge.js"))
    }

    // Both requests share one established socket. A stale port cannot receive
    // the bearer token by answering the first request with a redirect.
    fn call(&self, route: &str, payload: Option<&Value>) -> Result<Value> {
        let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, self.port));
        let stream = TcpStream::connect_timeout(&addr, TIMEOUT).map_err(|_| UNAVAILABLE)?;
        stream
            .set_read_timeout(Some(TIMEOUT))
            .map_err(|_| UNAVAILABLE)?;
        stream
            .set_write_timeout(Some(TIMEOUT))
            .map_err(|_| UNAVAILABLE)?;
        let mut reader = BufReader::new(stream);
        let (challenge, expected) = self.challenge();
        let proof = format!(
            "GET /api/desktop-proof?challenge={challenge} HTTP/1.1\r\nHost: {addr}\r\n\r\n"
        );
        reader
            .get_mut()
            .write_all(proof.as_bytes())
            .map_err(|_| UNAVAILABLE)?;
        if response(&mut reader)? != expected.as_bytes() {
            return Err(FOREIGN);
        }
        let (method, data) = match payload {
            Some(body) => ("POST", serde_json::to_vec(body).map_err(|_| INVALID)?),
            None => ("GET", Vec::new()),
        };
        let headers = format!(
            "{method} {route} HTTP/1.1\r\nHost: {addr}\r\nAuthorization: Bearer {}\r\n\
             Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            self.token,
            data.len()
        );
        let socket = reader.get_mut();
        socket
            .write_all(headers.as_bytes())
            .and_then(|_| socket.write_all(&data))
            .map_err(|_| UNAVAILABLE)?;
        serde_json::from_slice(&response(&mut reader)?).map_err(|_| UNAVAILABLE)
    }

    pub fn ping(&self) -> Result<bool> {
        self.call("/api/ping", None)?["busy"]
            .as_bool()
            .ok_or(UNAVAILABLE)
    }

    pub fn stop(&self) -> Result<()> {
        if self.ping()? {
            return Err(BUSY);
        }
        if self.call("/api/shutdown", Some(&json!({})))?["ok"] != true {
            return Err(UNAVAILABLE);
        }
        for _ in 0..40 {
            thread::sleep(Duration::from_millis(100));
            if self.ping().is_err() {
                thread::sleep(Duration::from_millis(250));
                return Ok(());
            }
        }
        Err(BUSY)
    }

    pub fn replay(&self, payload: &Value) -> Result<()> {
        const FAILED: &str = "草稿尚未恢复。备份已保留，请检查剩余空间并重试。";
        if self
            .call("/api/workbench/state", Some(payload))
            .map_err(|_| FAILED)?["ok"]
            != true
        {
            return Err(FAILED);
        }
        Ok(())
    }
}

// This private client only accepts Freehand's fixed-size JSON and proof responses.
fn response(stream: &mut impl BufRead) -> Result<Vec<u8>> {
    let mut head = Vec::new();
    while !head.ends_with(b"\r\n\r\n") {
        let left = 8192 - head.len();
        if left == 0
            || stream
                .take(left as u64)
                .read_until(b'\n', &mut head)
                .map_err(|_| UNAVAILABLE)?
                == 0
        {
            return Err(UNAVAILABLE);
        }
    }
    let mut headers = [httparse::EMPTY_HEADER; 32];
    let mut parsed = httparse::Response::new(&mut headers);
    if !parsed.parse(&head).map_err(|_| INVALID)?.is_complete() {
        return Err(INVALID);
    }
    match parsed.code {
        Some(200) => (),
        Some(409) => return Err(BUSY),
        _ => return Err(UNAVAILABLE),
    }
    let mut size = None;
    for field in parsed.headers.iter() {
        if field.name.eq_ignore_ascii_case("Transfer-Encoding") {
            return Err(INVALID);
        }
        if field.name.eq_ignore_ascii_case("Content-Length") {
            if size.is_some() {
                return Err(INVALID);
            }
            size = std::str::from_utf8(field.value)
                .ok()
                .and_then(|n| n.parse::<usize>().ok());
        }
    }
    let mut body = vec![0; size.filter(|n| *n <= 65536).ok_or(INVALID)?];
    stream.read_exact(&mut body).map_err(|_| UNAVAILABLE)?;
    Ok(body)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn restrict_origin_path_port_and_bearer() {
        let secret = Uuid::new_v4().simple().to_string();
        let parse = |prefix: &str, suffix: &str, stale| {
            let msg = json!({"url": format!("{prefix}/?token={secret}{suffix}"),"stale":stale});
            Service::parse(&serde_json::to_vec(&msg).unwrap())
        };
        let base = "http://127.0.0.1:8123";
        let server = parse(base, "", false).unwrap();
        assert!(server.accepts(&"http://127.0.0.1:8123/#abc".parse().unwrap()));
        for url in [
            "http://127.0.0.1:8124/",
            "http://127.0.0.1:8123/preview",
            "http://127.0.0.1:8123/?x",
            "http://user@127.0.0.1:8123/",
        ] {
            assert!(!server.accepts(&url.parse().unwrap()));
        }
        for origin in [
            "http://localhost:8123",
            "http://127.0.0.1:0",
            "http://127.0.0.1:81@other.invalid",
            "http://127.0.0.1:88888",
            "http://127.0.0.1:81/another",
            "https://127.0.0.1:8123",
        ] {
            assert!(parse(origin, "", false).is_err());
        }
        assert!(parse(base, "", true).is_err());
        assert!(parse(base, "&x=1", false).is_err());
    }

    #[test]
    fn refuses_redirects_and_oversized_or_truncated_responses() {
        for reply in [
            "302 Found\r\nContent-Length: 0",
            "200 OK\r\nContent-Length: 65537",
            "200 OK\r\nContent-Length: 120",
            "200 OK\r\nTransfer-Encoding: chunked",
        ] {
            let data = format!("HTTP/1.1 {reply}\r\n\r\n");
            assert!(response(&mut data.as_bytes()).is_err());
        }
    }
}

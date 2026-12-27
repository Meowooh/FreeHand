//! Keep one managed Codex proxy alive for the lifetime of a command.
//! Only this trusted process receives the one-command approval channel.
use anyhow::{Result, ensure};
use codex_network_proxy::{
    ManagedProxyLaunch, ManagedProxyRouting, NetworkDecision, NetworkPolicyRequest,
    NetworkProtocol, NetworkProxy, NetworkProxyConfig, NetworkProxyHandle,
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;
use tokio::sync::{Mutex, OnceCell};

#[derive(Deserialize)]
pub struct Broker {
    socket: PathBuf,
    #[serde(flatten)]
    metadata: serde_json::Map<String, Value>,
}

impl Broker {
    pub async fn ask(&self, request: Value) -> Result<bool> {
        let mut message = self.metadata.clone();
        let kind = request["kind"].as_str().unwrap_or("command").to_owned();
        message.insert("request".to_owned(), request);
        let mut bytes = serde_json::to_vec(&message)?;
        bytes.push(b'\n');
        let mut stream = BufReader::new(UnixStream::connect(&self.socket).await?);
        stream.get_mut().write_all(&bytes).await?;
        let mut reply = String::new();
        // Dropping the pending socket also retires the approval in Freehand.
        let wait = codex_guardian_reviewer::REVIEW_TIMEOUT + Duration::from_secs(52);
        tokio::time::timeout(wait, stream.read_line(&mut reply)).await??;
        let answer: Value = serde_json::from_str(&reply)?;
        let reason = answer["reason"].as_str().unwrap_or("review unavailable");
        let allowed = answer["allow"] == true && reason == "approved";
        let label = if self.metadata["reviewer"] == "ask" {
            "询问我"
        } else {
            "替我决定"
        };
        if allowed {
            eprintln!("[Freehand · {label}] {kind} approved");
        } else {
            eprintln!("[Freehand · {label}] {kind} refused: {reason}");
        }
        Ok(allowed)
    }
}

#[derive(Default)]
struct Decisions {
    // A new command gets a new cache. The host owns grants that outlive the command.
    targets: Mutex<HashMap<(String, u16, &'static str), Arc<OnceCell<bool>>>>,
}

pub async fn start(
    broker: Option<Arc<Broker>>,
    hosts: Vec<String>,
) -> Result<(NetworkProxy, NetworkProxyHandle)> {
    let mut config = NetworkProxyConfig {
        enabled: true,
        ..Default::default()
    };
    config.set_allowed_domains(hosts);
    let launch = ManagedProxyLaunch::local(
        config,
        Default::default(),
        Default::default(),
        Default::default(),
    )?;
    let cache = Arc::new(Decisions::default());
    let decide = move |req: NetworkPolicyRequest| {
        let broker = broker.clone();
        let cache = cache.clone();
        async move {
            let Some(broker) = broker else {
                return NetworkDecision::deny("read-only reviewer");
            };
            let protocol = match req.protocol {
                NetworkProtocol::Http => "http",
                NetworkProtocol::HttpsConnect => "https",
                NetworkProtocol::Socks5Tcp => "socks5_tcp",
                NetworkProtocol::Socks5Udp => "socks5_udp",
            };
            let key = (req.host.clone(), req.port, protocol);
            let cell = cache.targets.lock().await.entry(key).or_default().clone();
            let ok = cell.get_or_init(|| async {
                let request = json!({"kind":"network","host":req.host,"port":req.port,"protocol":protocol});
                broker.ask(request).await.unwrap_or(false)
            }).await;
            if *ok {
                NetworkDecision::Allow
            } else {
                NetworkDecision::deny("not approved")
            }
        }
    };
    let pair = NetworkProxy::start_managed(
        launch,
        ManagedProxyRouting::DedicatedListeners,
        Some(Arc::new(decide)),
        None,
    )
    .await?;
    ensure!(
        pair.1.proxy().is_some(),
        "Codex network proxy failed to start"
    );
    Ok(pair)
}

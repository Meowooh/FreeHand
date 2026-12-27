//! Thin Freehand host for the pinned Codex macOS execution and Guardian libraries.
//! Policy or sandbox failures propagate. Only an approved RequireEscalated
//! request or an explicit allow rule covering all segments can bypass Seatbelt.
mod guardian;
mod policy;
mod proxy;
mod reviewer;
mod tools;

use anyhow::{Context, Result, ensure};
use codex_guardian_reviewer::reviewer_permission_profile;
use codex_protocol::config_types::WindowsSandboxLevel;
use codex_protocol::models::{AdditionalPermissionProfile, PermissionProfile, SandboxPermissions};
use codex_protocol::permissions::{
    FileSystemAccessMode, FileSystemSandboxEntry, NetworkSandboxPolicy,
};
use codex_sandboxing::{
    SandboxCommand, SandboxExecutables, SandboxManager, SandboxNetwork, SandboxSelection,
    SandboxTransformRequest, SandboxType, policy_transforms::normalize_additional_permissions,
};
use codex_utils_path_uri::PathUri;
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashMap;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::PathBuf;
use std::sync::Arc;

fn shell_command(script: &str) -> Vec<String> {
    vec!["/bin/bash".into(), "-c".into(), script.to_owned()]
}

#[derive(Deserialize)]
struct Invocation {
    command: String,
    #[serde(default)]
    sandbox_permissions: SandboxPermissions,
    prefix_rule: Option<Vec<String>>,
    #[serde(default)]
    prefixes: Vec<Vec<String>>,
}
impl Invocation {
    fn review(&self) -> Value {
        policy::inspect(
            &self.command,
            self.sandbox_permissions,
            self.prefix_rule.as_ref(),
            &self.prefixes,
        )
    }
}

#[derive(Deserialize)]
struct Job {
    #[serde(flatten)]
    invocation: Invocation,
    project: PathBuf,
    cwd: PathBuf,
    env: HashMap<String, String>,
    broker: Option<Arc<proxy::Broker>>,
    #[serde(default)]
    hosts: Vec<String>,
    #[serde(default)]
    network_access: bool,
    #[serde(default)]
    deny_read: Vec<PathBuf>,
    additional_permissions: Option<AdditionalPermissionProfile>,
    request: Option<Value>,
    #[serde(default)]
    terminal: bool,
    #[serde(default)]
    reviewer: bool,
    #[serde(default)]
    tty: bool,
    shell: Option<String>,
    #[serde(default)]
    login: bool,
}

impl Job {
    fn profile(&self) -> Result<PermissionProfile> {
        // Keep Freehand's privileged transport and credential files out of both processes.
        let mut fs = PermissionProfile::workspace_write().file_system_sandbox_policy();
        for path in &self.deny_read {
            fs.entries.push(FileSystemSandboxEntry::new(
                PathUri::from_host_native_path(path)?.into(),
                FileSystemAccessMode::Deny,
            ));
        }
        let network = if self.network_access {
            NetworkSandboxPolicy::Enabled
        } else {
            NetworkSandboxPolicy::Restricted
        };
        let owner = PermissionProfile::from_runtime_permissions(&fs, network);
        Ok(if self.reviewer {
            reviewer_permission_profile(&owner)
        } else {
            owner
        })
    }

    async fn execute(mut self) -> Result<i32> {
        let decision = self.invocation.review();
        let mode = self.invocation.sandbox_permissions;
        if self.reviewer || self.terminal {
            ensure!(
                self.broker.is_none() && self.invocation.prefixes.is_empty(),
                "invalid isolated job"
            );
            ensure!(
                mode == SandboxPermissions::UseDefault && self.additional_permissions.is_none(),
                "permission overrides unavailable"
            );
            ensure!(decision["dangerous"] != true, "approval policy is never");
        }
        ensure!(
            self.reviewer || (self.shell.is_none() && !self.login),
            "unexpected shell"
        );
        let additional = match (mode, self.additional_permissions.take()) {
            (SandboxPermissions::WithAdditionalPermissions, Some(grant)) => {
                let grant = normalize_additional_permissions(grant).map_err(anyhow::Error::msg)?;
                ensure!(!grant.is_empty(), "empty additional_permissions");
                Some(grant)
            }
            (SandboxPermissions::UseDefault | SandboxPermissions::RequireEscalated, None) => None,
            _ => anyhow::bail!("mismatched additional_permissions"),
        };
        if decision["prompt"] == true {
            let mut request = self.request.take().unwrap_or_else(|| {
                json!({
                    "kind":"command", "reason":"执行需要审批的命令"
                })
            });
            request["prefix_rule"] = decision["prefix_rule"].clone();
            let broker = self.broker.as_ref().context("approval unavailable")?;
            if !broker.ask(request).await? {
                return Ok(126);
            }
        }
        let args = shell_command(&self.invocation.command);
        if mode.requires_escalated_permissions() || decision["bypass_sandbox"] == true {
            ensure!(
                !self.reviewer && !self.terminal && self.broker.is_some(),
                "approval unavailable"
            );
            let error = std::process::Command::new(&args[0])
                .args(&args[1..])
                .env_clear()
                .envs(&self.env)
                .current_dir(&self.cwd)
                .exec();
            return Err(error.into());
        }
        let profile = self.profile()?;
        let root = PathUri::from_host_native_path(&self.project)?;
        let cwd = PathUri::from_host_native_path(&self.cwd)?;
        let explicit_network = additional
            .as_ref()
            .and_then(|p| p.network.as_ref())
            .is_some_and(|n| n.enabled == Some(true));
        let network =
            if !self.terminal && !self.reviewer && !self.network_access && !explicit_network {
                Some(proxy::start(self.broker, self.hosts).await?)
            } else {
                None
            };
        let proxy = network.as_ref().map(|(p, _)| p);
        let manager = if self.terminal || self.tty {
            SandboxManager::for_inherited_terminal(&[])
        } else {
            SandboxManager::new()
        };
        let shell = self.shell.as_deref().unwrap_or(&args[0]);
        let shell_args = if self.terminal {
            vec!["--noprofile".into(), "--norc".into(), "-i".into()]
        } else if self.login {
            vec!["-lc".into(), self.invocation.command]
        } else {
            args[1..].to_vec()
        };
        let wrapped = manager.transform(SandboxTransformRequest {
            command: SandboxCommand {
                program: shell.into(),
                args: shell_args,
                cwd,
                env: self.env,
                managed_network: None,
                additional_permissions: additional,
            },
            permissions: &profile,
            workspace_roots: Some(std::slice::from_ref(&root)),
            selection: SandboxSelection::Explicit(SandboxType::MacosSeatbelt),
            network: SandboxNetwork::new(proxy.is_some(), proxy, None),
            sandbox_policy_cwd: &root,
            executables: SandboxExecutables::Launcher(None),
            use_legacy_landlock: false,
            windows_sandbox_level: WindowsSandboxLevel::Disabled,
        })?;
        ensure!(
            wrapped.backend() == SandboxType::MacosSeatbelt,
            "macOS Seatbelt unavailable"
        );
        let mut command = wrapped.into_direct_command()?;
        if network.is_none() {
            return Err(command.exec().into());
        }
        let status = tokio::process::Command::from(command)
            .kill_on_drop(true)
            .status()
            .await?;
        drop(network);
        Ok(status
            .code()
            .unwrap_or_else(|| 128 + status.signal().unwrap_or_default()))
    }
}

async fn run() -> Result<i32> {
    let arg = std::env::args().nth(1).context("missing operation")?;
    if arg == "--reviewer" {
        reviewer::serve().await?;
        return Ok(0);
    }
    let input = std::io::stdin().lock();
    let result = match arg.as_str() {
        "--catalog" => tools::catalog()?,
        "--instructions" => policy::instructions(serde_json::from_reader(input)?)?,
        "--inspect" => serde_json::from_reader::<_, Invocation>(input)?.review(),
        "--review" => guardian::prepare(serde_json::from_reader(input)?)?,
        "--review-status" => guardian::status(serde_json::from_reader(input)?)?,
        "--assessment" => guardian::parse(&serde_json::from_reader::<_, String>(input)?)?,
        _ => {
            drop(input);
            let data = std::fs::read(&arg)?;
            std::fs::remove_file(&arg)?;
            return serde_json::from_slice::<Job>(&data)?.execute().await;
        }
    };
    serde_json::to_writer(std::io::stdout().lock(), &result)?;
    Ok(0)
}

#[tokio::main(flavor = "current_thread")]
async fn main() {
    let code = run().await.unwrap_or_else(|error| {
        eprintln!("[Freehand] Codex sandbox: {error}");
        126
    });
    std::process::exit(code);
}

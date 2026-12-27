//! One short-lived local Codex tool host per investigation. The caller only
//! owns the request/response pipe. EOF drops the process store and its PTYs.
use crate::shell::{Shell, ShellInvocation, get_shell_by_model_provided_path};
use anyhow::{Context, Result, ensure};
use codex_exec_server::FileSystemSandboxContext;
use codex_guardian_reviewer::{REVIEW_TIMEOUT, reviewer_permission_profile};
use codex_protocol::config_types::WindowsSandboxLevel;
use codex_protocol::models::{AdditionalPermissionProfile, SandboxPermissions};
use codex_sandboxing::{
    SandboxCommand, SandboxExecutables, SandboxManager, SandboxNetwork, SandboxSelection,
    SandboxTransformRequest, SandboxType, SpawnOptions,
};
use codex_shell_command::shell_detect::detect_shell_type;
use codex_utils_head_tail_buffer::HeadTailBuffer;
use codex_utils_output_truncation::{
    TruncationPolicy, approx_tokens_from_byte_count, with_serialization_allowance,
};
use codex_utils_path_uri::PathUri;
use rand::{Rng, rng};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::{
    Arc, Mutex as StdMutex,
    atomic::{AtomicBool, Ordering},
};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::sync::{Mutex, watch};
use tokio::time::Instant;
use tokio_util::task::TaskTracker;

#[allow(dead_code)]
#[path = "../../upstream/codex-rs/core/src/unified_exec/errors.rs"]
mod errors;
#[path = "../../upstream/codex-rs/core/src/unified_exec/output.rs"]
mod output;
#[allow(dead_code)]
#[path = "../../upstream/codex-rs/core/src/unified_exec/process.rs"]
mod process;
#[allow(dead_code)]
#[path = "../../upstream/codex-rs/core/src/unified_exec/process_state.rs"]
mod process_state;
use errors::UnifiedExecError;
use output::CapturedStream;
use process::{OutputHandles, UnifiedExecProcess};

struct ProcessEntry {
    process: UnifiedExecProcess,
    tty: bool,
}
include!(concat!(env!("OUT_DIR"), "/exec.rs"));

mod stdin {
    use super::*;
    include!(concat!(env!("OUT_DIR"), "/stdin.rs"));
    #[derive(Deserialize)]
    pub(super) struct Input {
        pub session_id: i32,
        #[serde(flatten)]
        args: WriteStdinArgs,
    }
    impl Input {
        pub async fn write(
            &self,
            entry: &ProcessEntry,
            maximum: u64,
        ) -> Result<(u64, Option<usize>)> {
            let args = &self.args;
            let wait = if args.chars.is_empty() {
                args.yield_time_ms.clamp(MIN_EMPTY_YIELD_TIME_MS, maximum)
            } else {
                if entry.tty {
                    entry.process.write(args.chars.as_bytes()).await?;
                } else if args.chars == INTERRUPT {
                    entry.process.interrupt().await?;
                } else {
                    return Err(UnifiedExecError::StdinClosed.into());
                }
                args.yield_time_ms
                    .clamp(MIN_YIELD_TIME_MS, MAX_YIELD_TIME_MS)
            };
            Ok((wait, args.max_output_tokens))
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    project: PathBuf,
    env: HashMap<String, String>,
    deny_read: Vec<PathBuf>,
}

#[derive(Deserialize)]
struct Call {
    name: String,
    arguments: String,
}

struct Investigation {
    sandbox: FileSystemSandboxContext,
    shell: Arc<Shell>,
    env: HashMap<String, String>,
    manager: UnifiedExecProcessManager,
    tools: Value,
}

impl Investigation {
    fn new(settings: Settings) -> Result<Self> {
        let root = PathUri::from_host_native_path(&settings.project)?;
        let profile =
            reviewer_permission_profile(&crate::workspace_profile(&settings.deny_read, false)?);
        let shell = crate::shell::default_user_shell();
        let mut env = apply_unified_exec_env(settings.env);
        env.insert(
            "SHELL".into(),
            shell.shell_path.to_string_lossy().into_owned(),
        );
        Ok(Self {
            sandbox: FileSystemSandboxContext::from_permission_profile(profile, root),
            shell: Arc::new(shell),
            env,
            manager: UnifiedExecProcessManager::default(),
            tools: crate::tools::catalog()?["tools"].take(),
        })
    }

    async fn execute(&self, call: Call) -> Result<Value> {
        let args: Value = serde_json::from_str(&call.arguments)?;
        let spec = self
            .tools
            .as_array()
            .context("catalog")?
            .iter()
            .find(|t| t["name"] == call.name)
            .context("tool not available")?;
        let props = spec["parameters"]["properties"]
            .as_object()
            .context("schema")?;
        ensure!(
            args.as_object()
                .context("invalid arguments")?
                .keys()
                .all(|k| props.contains_key(k)),
            "unknown reviewer parameter"
        );
        match call.name.as_str() {
            "environment_info" => crate::context::describe(
                &self.sandbox,
                &self.shell.shell_path.to_string_lossy(),
                args,
            ),
            "view_image" => crate::context::view_image(&self.sandbox, args).await,
            "exec_command" => self.start(args).await,
            "write_stdin" => {
                let input: stdin::Input = serde_json::from_value(args)?;
                self.poll(input.session_id, Some(input), 0, None).await
            }
            _ => anyhow::bail!("reviewer tool not available"),
        }
    }

    async fn start(&self, args: Value) -> Result<Value> {
        let workdir: ExecCommandWorkdirArgs = serde_json::from_value(args.clone())?;
        let args: ExecCommandArgs = serde_json::from_value(args)?;
        ensure!(
            args.sandbox_permissions.unwrap_or_default() == SandboxPermissions::UseDefault
                && args.additional_permissions.is_none()
                && args.prefix_rule.is_none(),
            "approval policy is never"
        );
        let cwd = match workdir.workdir.filter(|s| !s.is_empty()) {
            Some(path) => self.sandbox.cwd.join(&path)?,
            None => self.sandbox.cwd.clone(),
        };
        let resolved = get_command(&args, self.shell.clone(), true).map_err(anyhow::Error::msg)?;
        ensure!(
            codex_shell_command::is_dangerous_command::dangerous_command_match(&resolved.command)
                .is_none(),
            "approval policy is never"
        );
        let (program, argv) = resolved.command.split_first().context("missing command")?;
        let wrapped = SandboxManager::new().transform(SandboxTransformRequest {
            command: SandboxCommand {
                program: program.into(),
                args: argv.to_vec(),
                cwd,
                env: self.env.clone(),
                managed_network: None,
                additional_permissions: None,
            },
            permissions: &self.sandbox.permissions,
            workspace_roots: Some(&self.sandbox.workspace_roots),
            selection: SandboxSelection::Explicit(SandboxType::MacosSeatbelt),
            network: SandboxNetwork::new(false, None, None),
            sandbox_policy_cwd: &self.sandbox.cwd,
            executables: SandboxExecutables::Launcher(None),
            use_legacy_landlock: false,
            windows_sandbox_level: WindowsSandboxLevel::Disabled,
        })?;
        let sandbox = wrapped.backend();
        ensure!(
            sandbox == SandboxType::MacosSeatbelt,
            "missing review sandbox"
        );
        let reservation = self.manager.reserve_process_id().await;
        let id = reservation.id();
        let spawned = wrapped
            .spawn(SpawnOptions {
                tty: args.tty,
                stdin_open: args.tty,
                inherited_fds: codex_utils_pty::ChildFds::Attached(&[]),
            })
            .await?;
        let process = UnifiedExecProcess::from_spawned(spawned, sandbox)
            .check_for_early_sandbox_denial()
            .await?;
        process.mark_managed();
        {
            let mut store = self.manager.process_store.lock().await;
            ensure!(
                store.processes.len() < MAX_UNIFIED_EXEC_PROCESSES,
                "too many terminals"
            );
            store.processes.insert(
                id,
                ProcessEntry {
                    process,
                    tty: args.tty,
                },
            );
        }
        self.poll(
            id,
            None,
            clamp_yield_time(args.yield_time_ms),
            args.max_output_tokens,
        )
        .await
    }

    async fn poll(
        &self,
        id: i32,
        input: Option<stdin::Input>,
        wait: u64,
        tokens: Option<usize>,
    ) -> Result<Value> {
        // The review has a single serial caller. No other review can look up these IDs.
        let mut store = self.manager.process_store.lock().await;
        let entry = store
            .processes
            .get(&id)
            .ok_or(UnifiedExecError::UnknownProcessId { process_id: id })?;
        let (wait, tokens) = match input {
            Some(args) => {
                args.write(entry, self.manager.max_write_stdin_yield_time_ms)
                    .await?
            }
            None => (wait, tokens),
        };
        let process = &entry.process;
        let start = Instant::now();
        let buffer = UnifiedExecProcessManager::collect_output_until_deadline(
            process.output_handles(),
            None,
            start + Duration::from_millis(wait),
        )
        .await;
        process.output_handles().collection_finished.cancel();
        let done = process.has_exited();
        let result = ExecCommandToolOutput {
            event_call_id: String::new(),
            chunk_id: generate_chunk_id(),
            wall_time: start.elapsed(),
            raw_output: CapturedStream::from(&buffer),
            truncation_policy: TruncationPolicy::Tokens(DEFAULT_MAX_OUTPUT_TOKENS),
            max_output_tokens: tokens,
            process_id: (!done).then_some(id),
            exit_code: process.exit_code(),
            original_token_count: usize::try_from(approx_tokens_from_byte_count(
                buffer.total_bytes(),
            ))
            .ok(),
            hook_command: None,
            tool_cwd: None,
        };
        if done {
            store.processes.remove(&id);
        }
        Ok(Value::String(result.response_text()))
    }
}

pub async fn serve() -> Result<()> {
    let mut input = BufReader::new(tokio::io::stdin()).lines();
    let mut output = tokio::io::stdout();
    let settings = input
        .next_line()
        .await?
        .context("missing review environment")?;
    let host = Investigation::new(serde_json::from_str(&settings)?)?;
    let expiry = Instant::now() + REVIEW_TIMEOUT;
    while let Some(line) = input.next_line().await? {
        let call = serde_json::from_str(&line)?;
        let result = tokio::select! {
            // The host sends the next call only after reading the current reply.
            // A closed pipe must interrupt even a long write_stdin poll.
            _ = input.next_line() => break,
            _ = tokio::time::sleep_until(expiry) => break,
            result = host.execute(call) => result,
        };
        let value = match result {
            Ok(value) => value,
            Err(err) => match err.downcast_ref::<UnifiedExecError>() {
                Some(
                    error @ (UnifiedExecError::StdinClosed
                    | UnifiedExecError::UnknownProcessId { .. }),
                ) => json!(error.to_string()),
                Some(UnifiedExecError::SandboxDenied { .. }) => json!("Command denied by sandbox"),
                _ => json!(
                    "Tool invocation failed: invalid arguments, unavailable session or sandbox restriction"
                ),
            },
        };
        let mut data = serde_json::to_vec(&value)?;
        data.push(b'\n');
        output.write_all(&data).await?;
        output.flush().await?;
    }
    Ok(())
}

//! Bind Codex's environment and image tools to the reviewer's one local executor.
use anyhow::{Result, ensure};
use codex_environment_id::RegisteredEnvironmentId;
use codex_exec_server::{
    ExecServerRuntimeOptions, ExecutorFileSystem, FileSystemSandboxContext, GetMetadataOptions,
    LOCAL_ENVIRONMENT_ID, LocalFileSystem, ReadFileOptions,
};
use codex_protocol::protocol::NetworkAccess;
use codex_tools::{JsonSchema, ResponsesApiTool, ToolSpec};
use codex_utils_image::{
    MAX_SANITIZED_IMAGE_BYTES, PromptImageDecoder, PromptImageMode, data_url_from_bytes,
    load_data_url_for_prompt_uncached,
};
use codex_utils_path_uri::PathUri;
use schemars::r#gen::SchemaSettings;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::Arc};

#[allow(dead_code)]
#[path = "../../upstream/codex-rs/core/src/context/environment_context.rs"]
mod environment_context;
use environment_context::{FileSystemContext, FileSystemFormat};
#[path = "../../upstream/codex-rs/core/src/context/world_state/environment/info.rs"]
mod info;
use info::EnvironmentInfo;
include!(concat!(env!("OUT_DIR"), "/environment.rs"));

pub fn spec() -> ToolSpec {
    EnvironmentInfoHandler.spec()
}

pub fn describe(ctx: &FileSystemSandboxContext, shell: &str, args: Value) -> Result<Value> {
    let args: EnvironmentInfoArgs = serde_json::from_value(args)?;
    ensure!(
        args.environment_id.as_str() == LOCAL_ENVIRONMENT_ID,
        "unknown environment"
    );
    let state = EnvironmentState {
        cwd: ctx.cwd.clone(),
        status: EnvironmentStatus::Available,
        shell: Some(shell.to_owned()),
        error: None,
        legacy_designation: false,
        filesystem: Some(Arc::new(FileSystemContext::from_permission_profile(
            &ctx.permissions,
            &ctx.workspace_roots,
            FileSystemFormat::Full,
        ))),
        network_access: Some(NetworkAccess::Restricted),
    };
    Ok(Value::String(serde_json::to_string(
        &state.into_info(&args.environment_id, None),
    )?))
}

pub async fn view_image(ctx: &FileSystemSandboxContext, args: Value) -> Result<Value> {
    let args: ViewImageArgs = serde_json::from_value(args)?;
    ensure!(args.detail.is_none(), "image detail not supported");
    let path = ctx.cwd.join(&args.path)?;
    // Let the Codex filesystem helper enforce the review profile on the actual
    // open, including symlink resolution. No unsandboxed read in the host.
    ensure!(
        ctx.should_read_from_sandbox(),
        "missing sandbox read restrictions"
    );
    let fs = LocalFileSystem::with_runtime_paths(ExecServerRuntimeOptions::new(
        std::env::current_exe()?,
        None,
    )?);
    let metadata = fs
        .get_metadata(&path, GetMetadataOptions::default(), Some(ctx))
        .await?;
    ensure!(
        metadata.is_file && metadata.size <= MAX_SANITIZED_IMAGE_BYTES as u64,
        "invalid image file"
    );
    let bytes = fs
        .read_file(&path, ReadFileOptions::default(), Some(ctx))
        .await?;
    ensure!(bytes.len() <= MAX_SANITIZED_IMAGE_BYTES, "oversized image");
    let image = load_data_url_for_prompt_uncached(
        &data_url_from_bytes("application/octet-stream", &bytes),
        PromptImageMode::HIGH_DETAIL,
        PromptImageDecoder::Sanitizer,
    )?;
    Ok(json!([{"type":"input_image","image_url":image.into_data_url()}]))
}
